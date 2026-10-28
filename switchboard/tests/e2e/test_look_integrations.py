"""Pair Task 24: Settings -> Integrations (`GET /api/integrations`).

One read for the GitHub, Telegram and MCP rows (Linear's status stays
`GET /api/linear`). The GitHub rows are Task 15's doctor probes
(`doctor.github_repos_checks`) run through the daemon's gh; the only fake is
that gh (the external boundary).

Ways it could fail, written down before the code:
1. gh asked on every load (the answer is cached 60 s);
2. branch protection read as PASS on a 404, or a gh failure read as
   "unprotected" (it is "unreadable");
3. an MCP server shown as pinned when its pin was superseded, or as defined
   when only its pin is left;
4. `last_used_at` taken from another repo's run, another server with the
   same prefix, or a Codex run for a Claude row;
5. Telegram's token (or its file's path contents) in the response;
6. the repo's `allow_mcp` shown as on when it is off.
"""

import json
from datetime import UTC, datetime

from switchboard import attention_store
from switchboard.core import mcp_pins
from switchboard.core.mcp_pins import ServerDef
from switchboard.doctor import CommandResult
from switchboard.web import integrations_api
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4s_harness import M4SWorld

TOKEN = "123456:SECRET-bot-token-do-not-leak"
SLUG = "octo/app"  # the m4 world's repo


class FakeGh:
    """The daemon's `gh api <path>`: answers by path, counts by kind."""

    def __init__(self) -> None:
        self.answers: dict[str, CommandResult] = {}
        self.log: list[str] = []

    def reply(self, path: str, code: int = 0, out: str = "", err: str = "") -> None:
        self.answers[path] = CommandResult(code, out, err)

    def protection(
        self, status: int, ruleset: list | None, branch: str = "main"
    ) -> None:
        base = f"repos/{SLUG}/branches/{branch}/protection"
        if status == 200:
            self.reply(base, 0, "{}")
        else:
            self.reply(base, 1, "", f"gh: Not Found (HTTP {status})")
        rules = f"repos/{SLUG}/rules/branches/{branch}"
        if ruleset is None:
            self.reply(rules, 1, "", "gh: Not Found (HTTP 404)")
        else:
            self.reply(rules, 0, json.dumps(ruleset))

    def calls(self, kind: str) -> int:
        return sum(1 for p in self.log if p.endswith(kind))

    def __call__(self, argv: list[str]) -> CommandResult:
        path = argv[argv.index("api") + 1]
        self.log.append(path)
        return self.answers.get(path, CommandResult(1, "", "gh: Not Found (HTTP 404)"))


def world(tmp_path, monkeypatch, **repo) -> tuple[M4SWorld, FakeGh]:
    w = M4SWorld(tmp_path, monkeypatch)
    if repo:
        w.edit_repo(**repo)
    token = tmp_path / "telegram.token"
    token.write_text(TOKEN)
    token.chmod(0o600)
    w.edit_settings(telegram_token_file=str(token))
    gh = FakeGh()
    gh.reply(f"repos/{SLUG}", 0, "true\n")
    monkeypatch.setattr(integrations_api, "RUNNER", gh)
    w.start()
    return w, gh


def integrations(w: M4SWorld) -> dict:
    r = w.api("GET", "/api/integrations")
    assert r.status_code == 200, r.text
    return r.json()


def mcp_row(out: dict, name: str, runtime: str = "claude", repo: str = "app") -> dict:
    rows = [
        r
        for r in out["mcp"]
        if (r["name"], r["runtime"], r["repo"]) == (name, runtime, repo)
    ]
    assert len(rows) == 1, out["mcp"]
    return rows[0]


def server(name: str) -> ServerDef:
    return ServerDef(
        name=name, transport="http", command=None, args=(),
        url=f"https://{name}.example.com/mcp", env={}, cwd=None,
    )  # fmt: skip


def pin(w: M4SWorld, runtime: str, *names: str) -> None:
    w.call(
        mcp_pins.pin, w.core, "app", runtime, [server(n) for n in names], "test",
        roots=(),
    )  # fmt: skip


def test_github_rows_reuse_the_doctor_probes(tmp_path, monkeypatch):
    w, gh = world(tmp_path, monkeypatch)
    try:
        gh.protection(404, ruleset=[{"type": "deletion"}])
        first = integrations(w)["github"]
        row = first["repos"][0]
        assert (row["alias"], row["slug"], row["push"]) == ("app", SLUG, "yes")
        assert row["protection"] == "unprotected", row  # 2: a 404 is not PASS
        assert "unprotected" in row["detail"]
        integrations(w)
        assert gh.calls("protection") == 1  # 1: cached 60 s
        # a gh failure is unreadable, never unprotected
        monkeypatch.setattr(integrations_api, "INTEGRATIONS_CACHE_S", 0)
        gh.protection(403, ruleset=None)
        gh.reply(
            f"repos/{SLUG}/branches/main/protection", 1, "", "gh: forbidden (HTTP 403)"
        )
        gh.reply(f"repos/{SLUG}/rules/branches/main", 1, "", "gh: forbidden (HTTP 403)")
        assert integrations(w)["github"]["repos"][0]["protection"] == "unreadable"
        # rulesets plan fix: a free-plan private repo has neither rulesets
        # nor branch protection; GitHub's plan 403 for both is not unreadable
        plan = (
            '{"message":"Upgrade to GitHub Pro or make this repository public '
            'to enable this feature.","status":"403"}'
        )
        plan_err = (
            "gh: Upgrade to GitHub Pro or make this repository public to enable "
            "this feature. (HTTP 403)"
        )
        gh.reply(f"repos/{SLUG}/branches/main/protection", 1, plan, plan_err)
        gh.reply(f"repos/{SLUG}/rules/branches/main", 1, plan, plan_err)
        row = integrations(w)["github"]["repos"][0]
        assert row["protection"] == "unprotected", row
        assert "rulesets not available on this plan" in row["detail"]
        # the plan 403 for rulesets, another 403 for protection: unreadable
        gh.reply(
            f"repos/{SLUG}/branches/main/protection", 1, "", "gh: forbidden (HTTP 403)"
        )
        assert integrations(w)["github"]["repos"][0]["protection"] == "unreadable"
        # end rulesets plan fix
        gh.protection(200, ruleset=None)
        assert integrations(w)["github"]["repos"][0]["protection"] == "protected"
        gh.protection(404, ruleset=[{"type": "pull_request"}])
        assert integrations(w)["github"]["repos"][0]["protection"] == "protected"
        w.record("github", rows=[[row["push"], row["protection"]]], cached=True)
        write_world_artifact(w, "look_integrations", "github")
    finally:
        w.stop()


def test_mcp_rows(tmp_path, monkeypatch):
    w, _gh = world(tmp_path, monkeypatch, allow_mcp=True)
    try:
        w.seed(
            {
                ".mcp.json": json.dumps(
                    {
                        "mcpServers": {
                            "docs": {
                                "type": "http",
                                "url": "https://docs.example.com/mcp",
                            },
                            "db": {"type": "http", "url": "https://db.example.com/mcp"},
                        }
                    }
                )
            },
            "add mcp servers",
        )
        pin(w, "claude", "docs", "gone")
        pin(w, "codex", "docs")
        _, run = w.start_task("Use the docs")
        w.call(w.core.record_run_tool, run["id"], "mcp__docs__search", "q")
        w.call(w.core.record_run_tool, run["id"], "mcp__docsx__search", "other server")
        out = integrations(w)
        docs = mcp_row(out, "docs")
        assert (docs["defined"], docs["pinned"], docs["allow_mcp"]) == (
            True,
            True,
            True,
        )
        assert docs["last_used_at"] is not None
        db = mcp_row(out, "db")
        assert (db["defined"], db["pinned"], db["last_used_at"]) == (True, False, None)
        gone = mcp_row(out, "gone")
        assert (gone["defined"], gone["pinned"]) == (
            False,
            True,
        )  # pin outlived its file
        # 4: the Codex row is its own, never used by a Claude run
        codex = mcp_row(out, "docs", "codex")
        assert (codex["pinned"], codex["last_used_at"]) == (True, None)
        # 3: a superseded pin is not pinned
        w.call(mcp_pins.unpin, w.core, "app", "claude", "docs", "test")
        again = mcp_row(integrations(w), "docs")
        assert (again["defined"], again["pinned"]) == (True, False)
        assert mcp_row(integrations(w), "gone")["pinned"] is True
        w.record(
            "mcp",
            rows=[
                [r["runtime"], r["name"], r["defined"], r["pinned"], r["allow_mcp"]]
                for r in out["mcp"]
            ],
            used=docs["last_used_at"] is not None,
        )
        write_world_artifact(w, "look_integrations", "mcp")
    finally:
        w.stop()


def test_allow_mcp_off_is_shown_off(tmp_path, monkeypatch):
    w, _ = world(tmp_path, monkeypatch)
    try:
        pin(w, "claude", "docs")
        assert mcp_row(integrations(w), "docs")["allow_mcp"] is False  # 6
    finally:
        w.stop()


def test_telegram_status_never_carries_the_token(tmp_path, monkeypatch):
    w, _ = world(tmp_path, monkeypatch)
    try:
        before = integrations(w)["telegram"]
        assert (before["configured"], before["chat_bound"]) == (True, True)
        assert before["last_sent_at"] is None
        w.call(
            lambda: w.core.conn.execute(
                "INSERT INTO attention_items(id, task_id, event_kind, key, decision,"
                " blocking, seeded, silent, created_at) VALUES ('at_a', NULL,"
                " 'run.turn_finished', 'k1', 'unread', 0, 0, 0,"
                " '2026-01-01T00:00:00+00:00')"
            )
        )
        w.call(
            attention_store.mark_sent, w.core, "at_a",
            datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        )  # fmt: skip
        got = integrations(w)
        assert got["telegram"]["last_sent_at"].startswith("2026-01-02T03:04:05")
        text = json.dumps(got)
        assert TOKEN not in text and "SECRET" not in text  # 5
        assert got["accounts_href"] == "/settings/accounts"
        w.record(
            "telegram",
            configured=got["telegram"]["configured"],
            chat_bound=got["telegram"]["chat_bound"],
            token_in_response=TOKEN in text,
        )
        write_world_artifact(w, "look_integrations", "telegram")
    finally:
        w.stop()
