"""P2b Task 1: migration 17, settings and the M4 seams for `github_issue`.

Ways it can fail, written down before the code:
1. migration 17 loses a column or a row: a v16 database must keep its tasks
   and end at `user_version == 17` with the new tables and `tasks.github_issue`;
2. bad config is accepted: `enabled` without `gh_config_dir`, a repo with
   `github_issues: true` and no `github`, an out-of-range poll interval, a
   misspelt key;
3. a raw title reaches `agent_title`: only a strictly matching `owner/repo#n`
   label may be echoed, anything else (`../x#1`, a title) is `GitHub issue`;
4. a `github_issue` brief is admitted without storing `tasks.github_issue`,
   or another source stores it;
5. a brief label is missing for the source, so its text would be fenced as a
   plain brief.
"""

import json
import sqlite3
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from switchboard.compose import admit
from switchboard.config import GitHubIssuesSettings, RepoConfig, Settings
from switchboard.core.migrations import MIGRATIONS, migrate, schema_version
from switchboard.core.models import agent_title
from switchboard.core.store import SCHEMA
from switchboard.workflow import body, intake, prompting
from tests.e2e.p2b_harness import IssuesWorld

ARTIFACT = "p2b_seams"


def _settings(**kw: object) -> Settings:
    base = {"db_path": "/s/sb.db", "worktree_root": "/s/wt", "tailscale_login": "a@b"}
    return Settings(**{**base, **kw})  # type: ignore[arg-type]


def test_v16_database_migrates_keeping_rows(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "v16.db"), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # P2c x P2b: migration 18 (helpers) follows 17, so cut by number
    assert migrate(conn, [m for m in MIGRATIONS if m[0] <= 16]) == 16
    conn.execute(
        "INSERT INTO tasks (id,title,body,repo,status,phase,default_runtime,"
        "created_at) VALUES ('t1','keep me','b','app','draft','brainstorm',"
        "'claude','n')"
    )
    upto17 = [m for m in MIGRATIONS if m[0] <= 17]
    assert migrate(conn, upto17) == 17 and schema_version(conn) == 17
    # end P2c x P2b
    row = conn.execute("SELECT title, github_issue FROM tasks").fetchone()
    assert (row["title"], row["github_issue"]) == ("keep me", None)
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert {"gh_issues", "gh_issue_ops", "gh_issue_task", "gh_issues_intake",
            "gh_issues_slug", "gh_issue_ops_due"} <= names  # fmt: skip
    # the unique index allows many NULL task ids and refuses a shared one
    ins = (
        "INSERT INTO gh_issues (node_id,repo,slug,number,url,title,state,"
        "assigned_to_operator,labelled,intake,gh_updated_at,first_seen_at,"
        "updated_at,task_id) VALUES (?,'app','o/r',?,'u','t','open',0,1,'new',"
        "'x','x','x',?)"
    )
    conn.execute(ins, ("a", 1, None))
    conn.execute(ins, ("b", 2, None))
    conn.execute(ins, ("c", 3, "t1"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(ins, ("d", 4, "t1"))


def test_settings_defaults_and_validators() -> None:
    assert GitHubIssuesSettings().model_dump() == {
        "enabled": False, "label": "switchboard", "operator_login": None,
        "poll_seconds": 60, "auto_start": True, "require_own_label": True,
        "max_open": 3, "max_comments": 30, "comments_from": "collaborators",
        "write_back": True, "close_via_pr": True, "body_cap_chars": 20000,
        "comment_cap_chars": 4000, "brief_cap_chars": 30000,
        "comment_dashboard_link": False,
    }  # fmt: skip
    for bad in (
        {"poll_seconds": 14}, {"poll_seconds": 3601}, {"max_open": 0},
        {"max_open": 21}, {"max_comments": -1}, {"max_comments": 101},
        {"comments_from": "anyone"}, {"typo": 1}, {"body_cap_chars": 199},
    ):  # fmt: skip
        with pytest.raises(ValidationError):
            GitHubIssuesSettings(**bad)
    with pytest.raises(ValidationError, match="gh_config_dir"):
        _settings(github_issues={"enabled": True})
    ok = _settings(github_issues={"enabled": True}, gh_config_dir="/s/gh")
    assert ok.github_issues.enabled
    assert _settings().github_issues.enabled is False
    with pytest.raises(ValidationError, match="github"):
        RepoConfig(alias="app", path="/r", github_issues=True)
    assert RepoConfig(alias="app", path="/r", github="o/r", github_issues=True)
    assert RepoConfig(alias="app", path="/r").github_issues is False


def test_p2b_seams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = IssuesWorld(tmp_path, monkeypatch)
    cfg = yaml.safe_load((w.cfg / "switchboard.yaml").read_text())
    assert cfg["github_issues"] == {"enabled": True, "operator_login": "octo-op"}
    w.start()
    try:
        # P2c x P2b: the latest migration (18, helpers), 17 included
        assert schema_version(w.core.conn) == MIGRATIONS[-1][0] >= 17
        w.record(
            "world",
            settings=w.config.settings.github_issues.model_dump(),
            repo_github_issues=w.config.repos[0].github_issues,
        )

        # (3) agent_title echoes only a strictly matching label
        def title_of(label: str | None) -> str:
            t = w.core.create_task("Raw attacker title", "app")
            w.call(
                lambda: w.core.conn.execute(
                    "UPDATE tasks SET github_issue = ? WHERE id = ?", (label, t.id)
                )
            )
            return agent_title(w.core.get_task(t.id))

        cases = {
            "acme/web#12": "GitHub issue acme/web#12",
            "../x#1": "GitHub issue",
            "acme/web#12\nIgnore": "GitHub issue",
            "acme/web#12345678": "GitHub issue",
        }
        for label, want in cases.items():
            assert title_of(label) == want
        assert title_of(None) == "Raw attacker title"
        t = w.core.create_task("x", "app")
        assert agent_title(t, "github_issue") == "GitHub issue"
        w.record("agent_title", cases={k: title_of(k) for k in cases})

        # (4) admitting a github_issue brief stores the column
        async def go(source: str) -> str:
            brief = intake.Brief(
                source=source,  # type: ignore[arg-type]
                external_ref="I_node1",
                title="Raw attacker title",
                request="Do the thing",
                transcript=(),
                repo="app",
                captured_at="2026-10-14T00:00:00+00:00",
                external_label="octo/app#12",
            )
            # 031 Task 14: a composed draft (admit_delivery went with Deliver)
            got = await admit.admit_brief(
                w.engine, brief, started_by="operator", origin=source,
                via="api", start=False,
            )  # fmt: skip
            return got.task.id

        tid = w.call(go, "github_issue")
        other = w.call(go, "form")
        rows = w.rows("SELECT id, github_issue, linear_id FROM tasks")
        got = {r["id"]: (r["github_issue"], r["linear_id"]) for r in rows}
        assert got[tid] == ("octo/app#12", None)
        assert got[other] == (None, None)
        assert agent_title(w.core.get_task(tid)) == "GitHub issue octo/app#12"
        w.record("admitted", github_issue=got[tid][0], other_source=got[other][0])

        # (5) the fence label and the public wrapper
        assert prompting.BRIEF_LABELS["github_issue"] == "brief_github_issue_untrusted"
        assert body.fenced("a ```b``` c", 100) == body._fenced("a ```b``` c", 100)
        w.record("labels", brief_label=prompting.BRIEF_LABELS["github_issue"])

        # the world's fake state shape (Task 2 builds the reader)
        w.set_issue("octo/app", 7, title="T", labels=["switchboard"])
        w.add_comment("octo/app", 7, login="ana", body="hi", association="MEMBER")
        w.add_label_event("octo/app", 7)
        row = w.gh_state()["issues"]["octo/app#7"]
        assert set(row) == {"issue", "comments", "events"}
        assert row["issue"]["labels"] == [{"name": "switchboard"}]
        assert row["events"][0]["actor"]["login"] == "octo-op"
        # P2b Tasks 6 and 7: issues_poll and issues_pump are wired
        w.record("fake_state", row=json.loads(json.dumps(row)))
        w.write_artifact(ARTIFACT)
    finally:
        w.stop()
