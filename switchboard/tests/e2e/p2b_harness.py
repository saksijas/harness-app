"""The Phase 2b end-to-end harness (GitHub issues intake).

`IssuesWorld` is Phase 2a's `P2World` with GitHub issues switched on:

- config: `github_issues.enabled` with `operator_login` (default `octo-op`)
  in switchboard.yaml, and `github_issues: true` on the repo `app`
  (slug octo/app), written before the daemon is built;
- the fake gh's issue state lives under the top-level `issues` key of
  `$GH_CONFIG_DIR/fake_state.json`: `issues["<slug>#<n>"] = {"issue": {...},
  "comments": [...], "events": [...]}`. `set_issue`, `add_comment` and
  `add_label_event` only write that shape (Task 2 builds the fake that reads
  it);
- `issues_poll()` (one intake pass, Task 6) and `issues_pump()` (one outbox
  pass, Task 7) raise NotImplementedError until those tasks wire them.

Ways this harness could make a scenario lie, written down before the code:
1. a helper rewrites the whole `issues` map and drops another issue's
   comments or events (every helper edits one key);
2. issue ids or timestamps come from the host clock, so an artifact differs
   between two runs (defaults are derived from slug and number; times from the
   world's clock);
3. the world polls on its own (nothing here schedules a pass).
"""

from pathlib import Path
from typing import Any

from switchboard.core.github import github_auth, run_cmd  # P2b Task 7
from switchboard.github_issues.api import IssuesApi  # P2b Task 7
from switchboard.github_issues.outbox import GhIssueOutbox  # P2b Task 7
from tests.e2e.p2_harness import P2World

SLUG = "octo/app"
OPERATOR = "octo-op"


class IssuesWorld(P2World):
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        operator_login: str | None = OPERATOR,
        github_issues: dict[str, Any] | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        self.operator_login = operator_login
        settings = {**(github_issues or {}), "enabled": True}
        if operator_login is not None:
            settings.setdefault("operator_login", operator_login)
        self.edit_settings(github_issues=settings)
        self.edit_repo(github_issues=True)

    # --- the fake's issue state ---------------------------------------------

    def _now(self) -> str:
        return self.clock().strftime("%Y-%m-%dT%H:%M:%SZ")

    def _issue_row(self, slug: str, number: int) -> dict:
        issues = self.gh_state().get("issues", {})
        return issues.get(f"{slug}#{number}") or {
            "issue": {
                "number": number,
                "node_id": f"I_{slug.replace('/', '_')}_{number}",
                "html_url": f"https://github.com/{slug}/issues/{number}",
                "title": f"Issue {number}",
                "body": "",
                "state": "open",
                "state_reason": None,
                "user": {"login": "reporter"},
                "labels": [],
                "assignees": [],
                "created_at": self._now(),
                "updated_at": self._now(),
            },
            "comments": [],
            "events": [],
        }

    def _write_issue(self, slug: str, number: int, row: dict) -> None:
        issues = self.gh_state().get("issues", {})
        issues[f"{slug}#{number}"] = row
        self.set_gh(issues=issues)

    def set_issue(self, slug: str, number: int, **fields: Any) -> dict:
        """Create or update one issue (an open issue with no labels, comments
        or events to start with); a `labels` list of names is stored as
        `{"name": ...}` objects. `updated_at` moves to the world's time."""
        row = self._issue_row(slug, number)
        if "labels" in fields:
            fields["labels"] = [
                {"name": x} if isinstance(x, str) else x for x in fields["labels"]
            ]
        row["issue"].update(fields)
        if "updated_at" not in fields:
            row["issue"]["updated_at"] = self._now()
        self._write_issue(slug, number, row)
        return row["issue"]

    def add_comment(
        self,
        slug: str,
        number: int,
        *,
        login: str = "reporter",
        body: str = "a comment",
        association: str = "NONE",
        **fields: Any,
    ) -> dict:
        """Append one issue comment; its id is the next free integer."""
        row = self._issue_row(slug, number)
        comment = {
            "id": 1000 + len(row["comments"]) + 1,
            "user": {"login": login},
            "author_association": association,
            "body": body,
            "created_at": self._now(),
            **fields,
        }
        row["comments"].append(comment)
        self._write_issue(slug, number, row)
        return comment

    def add_label_event(
        self,
        slug: str,
        number: int,
        *,
        label: str = "switchboard",
        actor: str | None = None,
        event: str = "labeled",
        **fields: Any,
    ) -> dict:
        """Append one `labeled`/`unlabeled` timeline event by `actor` (the
        operator when omitted)."""
        row = self._issue_row(slug, number)
        ev = {
            "id": 5000 + len(row["events"]) + 1,
            "event": event,
            "actor": {"login": actor or self.operator_login or OPERATOR},
            "label": {"name": label},
            "created_at": self._now(),
            **fields,
        }
        row["events"].append(ev)
        self._write_issue(slug, number, row)
        return ev

    # --- passes (wired by later tasks) ------------------------------------------

    # P2b Task 6
    def issues_intake(self) -> Any:
        """The running daemon's `GitHubIssuesIntake`, built once per app the
        way Task 8's app will (the daemon's config, engine and gh login; its
        `GitHubIssueSource` registered), so a Start and a poll share one
        `poll_lock`."""
        from switchboard.core.github import github_auth
        from switchboard.github_issues import intake as gi
        from switchboard.github_issues.api import IssuesApi
        from switchboard.workflow import intake as wintake

        if getattr(self, "_gi_app", None) is not self.app:
            auth = github_auth(self.config)
            assert auth is not None, "the world has no gh_config_dir"
            self._gi = gi.GitHubIssuesIntake(
                self.core, self.config, self.engine, lambda: IssuesApi(auth)
            )
            self._gi_source = gi.GitHubIssueSource(self._gi.kick)
            wintake.register_source(self._gi_source)
            self._gi_app = self.app
        return self._gi

    def stop(self) -> None:
        """SOURCES is process-global: the source leaves with its daemon (as
        the app's lifespan does for Linear's)."""
        from switchboard.workflow import intake as wintake

        source = getattr(self, "_gi_source", None)
        if source is not None:
            wintake.unregister_source(source)
            self._gi_source = None
        super().stop()

    def issues_poll(self, *, force: bool = False) -> Any:
        """One intake pass at the world's time (Task 6): `poll_once`, called
        directly (Task 8 schedules it as a job); its PollStatus."""
        return self.call(self.issues_intake().poll_once, force=force)

    # end P2b Task 6

    # P2b Task 7
    def issues_pump(self) -> int:
        """One outbox pass at the world's time, through the daemon's own gh
        login and the fake gh; the number of ops that reached a final state.
        The fake stamps new comments with the world's time. A fresh outbox
        each pass: its state is the database's."""
        self.set_gh(now=self._now())
        api = IssuesApi(github_auth(self.config), run_cmd)
        return self.call(GhIssueOutbox(self.core, self.config).pump, api)

    # end P2b Task 7
