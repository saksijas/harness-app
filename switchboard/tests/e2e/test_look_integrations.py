"""Pair Task 24: Settings -> Integrations (`GET /api/integrations`).

One read for the GitHub, Telegram and MCP rows (Linear's status stays
`GET /api/linear`). The GitHub rows are Task 15's doctor probes
(`doctor.github_repos_checks`) run through the daemon's gh; the only fake is
that gh (the external boundary).

Ways it could fail, written down before the code:
1. gh asked on every load (083 S2: the GitHub rows are a snapshot only its
   refresher fills; a read never runs gh);
2. branch protection read as PASS on a 404, or a gh failure read as
   "unprotected" (it is "unreadable");
3. an MCP server shown as pinned when its pin was superseded, or as defined
   when only its pin is left;
4. `last_used_at` taken from another repo's run, another server with the
   same prefix, or a Codex run for a Claude row;
5. Telegram's token (or its file's path contents) in the response;
6. the repo's `allow_mcp` shown as on when it is off.

083 S2, the snapshot:
7. a first read before any fill waits for gh, or is not a 200 saying
   `refreshing`;
8. a hanging gh delays the read;
9. a refresh that raises empties the rows, or turns the read into a 500;
10. two refreshes asked for at once run gh twice;
11. (fix round 1) a first fill that keeps failing is fetched again on every
    read (the page polls), or never says why;
12. (fix round 1) the orchestrator told "not signed in" when GitHub was
    never read.

H3, the MCP definitions (git reads, four per repo and runtime, ~90 ms a repo
on every read before; ~934 ms on the live daemon):
13. a warm read still runs the git reads, or takes 500 ms or more while they
    are slow;
14. a first read waits for them, or shows a pinned server as "not on the
    default branch" before they are read;
15. a server added on the default branch never shows up (Refresh, or the
    refresher, does not re-read);
16. a failing read empties the rows, or never says why.
"""

import json
import threading
import time
from datetime import UTC, datetime, timedelta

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
        # 083 S2: a gh that hangs (up to 5 s, until the test releases it)
        # or raises
        self.hang: threading.Event | None = None
        self.hung = threading.Event()
        self.boom = False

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
        if self.boom:
            raise RuntimeError("gh exploded")
        if self.hang is not None:
            self.hung.set()
            self.hang.wait(5)  # fix round 1: a read that waited fails fast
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


# 083 S2
def snap(w: M4SWorld):
    return w.app.state.snapshots["integrations.github"]


def mcp_snap(w: M4SWorld):  # H3
    return w.app.state.snapshots["integrations.mcp"]


def settle(w: M4SWorld) -> None:
    """Both snapshots' refreshes in flight have ended (H3)."""
    w.call(snap(w).settled)
    w.call(mcp_snap(w).settled)


def refresh(w: M4SWorld) -> dict:
    """The refresher has run once more (after any in flight); the read."""
    settle(w)  # H3
    assert w.call(snap(w).refresh) is True
    assert w.call(mcp_snap(w).refresh) is True  # H3
    out = integrations(w)
    assert (out["refreshing"], out["as_of"] is not None) == (False, True)
    return out


# end 083 S2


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
        first = refresh(w)["github"]
        row = first["repos"][0]
        assert (row["alias"], row["slug"], row["push"]) == ("app", SLUG, "yes")
        assert row["protection"] == "unprotected", row  # 2: a 404 is not PASS
        assert "unprotected" in row["detail"]
        integrations(w)
        integrations(w)
        assert gh.calls("protection") == 1  # 1: reads never run gh
        # a gh failure is unreadable, never unprotected
        gh.protection(403, ruleset=None)
        gh.reply(
            f"repos/{SLUG}/branches/main/protection", 1, "", "gh: forbidden (HTTP 403)"
        )
        gh.reply(f"repos/{SLUG}/rules/branches/main", 1, "", "gh: forbidden (HTTP 403)")
        assert integrations(w)["github"]["repos"][0]["protection"] == "unprotected"
        assert refresh(w)["github"]["repos"][0]["protection"] == "unreadable"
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
        row = refresh(w)["github"]["repos"][0]
        assert row["protection"] == "unprotected", row
        assert "rulesets not available on this plan" in row["detail"]
        # the plan 403 for rulesets, another 403 for protection: unreadable
        gh.reply(
            f"repos/{SLUG}/branches/main/protection", 1, "", "gh: forbidden (HTTP 403)"
        )
        assert refresh(w)["github"]["repos"][0]["protection"] == "unreadable"
        # end rulesets plan fix
        gh.protection(200, ruleset=None)
        assert refresh(w)["github"]["repos"][0]["protection"] == "protected"
        gh.protection(404, ruleset=[{"type": "pull_request"}])
        assert refresh(w)["github"]["repos"][0]["protection"] == "protected"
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
        out = refresh(w)  # H3: the definitions are the snapshot's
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
        assert mcp_row(refresh(w), "docs")["allow_mcp"] is False  # 6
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


# --- 083 S2: the snapshot ------------------------------------------------------


def test_first_read_answers_at_once_then_fills(tmp_path, monkeypatch):
    w, gh = world(tmp_path, monkeypatch)
    try:
        gh.protection(200, ruleset=None)
        hang = gh.hang = threading.Event()  # 7: the first fill cannot finish
        first = integrations(w)
        assert first["refreshing"] is True and first["as_of"] is None
        assert first["github"]["repos"] == []
        assert first["telegram"]["configured"] is True  # Core's rows are live
        hang.set()
        gh.hang = None
        out = refresh(w)
        assert [(r["alias"], r["protection"]) for r in out["github"]["repos"]] == [
            ("app", "protected")
        ]
        w.record(
            "1 first read, then filled",
            first=[first["refreshing"], first["as_of"], first["github"]["repos"]],
            filled=[out["refreshing"], out["as_of"] is not None,
                    [r["protection"] for r in out["github"]["repos"]]],
        )  # fmt: skip
        write_world_artifact(w, "look_integrations", "snapshot_first")
    finally:
        if gh.hang is not None:
            gh.hang.set()
        w.stop()


def test_a_hanging_gh_never_delays_the_read(tmp_path, monkeypatch):
    w, gh = world(tmp_path, monkeypatch)
    hang = threading.Event()
    try:
        gh.protection(200, ruleset=None)
        good = refresh(w)["github"]
        fetches = snap(w).fetches
        gh.hang = hang  # 8: gh now hangs for 30 s unless released
        a = w.api("POST", "/api/integrations/refresh")
        b = w.api("POST", "/api/integrations/refresh")
        assert (a.status_code, b.status_code) == (202, 202)
        assert a.json()["refreshing"] is True and b.json()["refreshing"] is True
        assert gh.hung.wait(2), "the refresh never reached gh"
        out = integrations(w)  # answered while gh is still held
        assert not hang.is_set()
        assert out["refreshing"] is True
        assert out["github"] == good  # the last good rows
        assert snap(w).fetches == fetches + 1  # 10: two asks, one fetch
        hang.set()
        settle(w)  # H3: Refresh kicked the MCP snapshot too
        assert integrations(w)["refreshing"] is False
        assert snap(w).fetches == fetches + 1
        w.record(
            "1 gh hangs: the read answers from the snapshot; two refreshes, one fetch",
            during=[out["refreshing"], out["github"] == good],
            fetches=snap(w).fetches - fetches,
        )
        write_world_artifact(w, "look_integrations", "snapshot_hang")
    finally:
        hang.set()
        w.stop()


def test_a_failing_refresh_keeps_the_last_rows(tmp_path, monkeypatch):
    w, gh = world(tmp_path, monkeypatch)
    try:
        gh.protection(200, ruleset=None)
        good = refresh(w)
        gh.boom = True  # 9: the refresher raises
        assert w.call(snap(w).refresh) is False
        out = integrations(w)  # still a 200
        assert out["github"] == good["github"]
        assert (out["as_of"], out["refreshing"]) == (good["as_of"], False)
        w.record(
            "1 a raising refresh keeps the last rows",
            kept=out["github"] == good["github"], as_of_kept=True,
        )  # fmt: skip
        write_world_artifact(w, "look_integrations", "snapshot_fails")
    finally:
        w.stop()


# fix round 1
def test_a_failing_first_fill_backs_off_and_says_why(tmp_path, monkeypatch):
    w, gh = world(tmp_path, monkeypatch)
    try:
        gh.boom = True  # gh is broken from the start
        first = integrations(w)  # the first read starts the fill
        settle(w)  # H3
        fetches = snap(w).fetches
        assert fetches == 1
        polls = [integrations(w) for _ in range(5)]  # 11: the page polls
        settle(w)  # H3
        assert snap(w).fetches == 1  # no fetch inside the backoff
        last = polls[-1]
        assert (last["refreshing"], last["as_of"]) == (False, None)
        assert last["refresh_error"] == "an unexpected error (RuntimeError)"
        assert "gh exploded" not in json.dumps(last)  # never the raw text
        # 12: the orchestrator's words: unknown, with the reason
        tool = integrations_api.status_words(
            integrations_api.IntegrationsOut(**last), _LinearOff()
        )["github"]
        assert (tool["status"], tool["signed_in"]) == ("unknown", None)
        assert tool["refresh_error"] == last["refresh_error"]
        # Retry (POST) asks at once, inside the backoff
        r = w.api("POST", "/api/integrations/refresh")
        assert r.status_code == 202
        w.call(snap(w).settled)
        assert snap(w).fetches == 2
        # past the backoff a read asks again; gh is back
        gh.boom = False
        gh.protection(200, ruleset=None)
        w.clock.advance(timedelta(minutes=5))
        integrations(w)
        settle(w)  # H3
        assert snap(w).fetches == 3
        healed = integrations(w)
        assert healed["refresh_error"] is None and healed["as_of"] is not None
        w.record(
            "1 a failing first fill: one fetch per backoff, the reason shown",
            first_refreshing=first["refreshing"],
            fetches_in_backoff=1,
            refresh_error=last["refresh_error"],
            tool=[tool["status"], tool["signed_in"], tool["refresh_error"]],
            retry_fetches=2, after_backoff=3,
            healed=[healed["refresh_error"], healed["as_of"] is not None],
        )  # fmt: skip
        write_world_artifact(w, "look_integrations", "snapshot_backoff")
    finally:
        w.stop()


class _LinearOff:
    on = False
    configured = False
    signed_in = False
    last_error = None
    last_poll_at = None
    open = 0


# end fix round 1


# H3: the MCP definitions are a snapshot ------------------------------------


class SlowDefs:
    """`_defined` (the git reads), slowed: each call takes `delay` s, held
    until released when `hold` is set, and raises when `boom`."""

    def __init__(self, real, delay: float) -> None:
        self.real, self.delay, self.calls = real, delay, 0
        self.hold: threading.Event | None = None
        self.boom = False

    def __call__(self, repo, runtime):
        self.calls += 1
        if self.hold is not None:
            self.hold.wait(5)
        time.sleep(self.delay)
        if self.boom:
            raise RuntimeError("git exploded")
        return self.real(repo, runtime)


def _mcp_file(*names: str) -> dict[str, str]:
    servers = {n: {"type": "http", "url": f"https://{n}.example.com/mcp"} for n in names}
    return {".mcp.json": json.dumps({"mcpServers": servers})}


def test_a_warm_read_never_runs_the_git_reads(tmp_path, monkeypatch):
    w, gh = world(tmp_path, monkeypatch, allow_mcp=True)
    slow = SlowDefs(integrations_api._defined, delay=0.4)
    monkeypatch.setattr(integrations_api, "_defined", slow)
    hold = threading.Event()
    try:
        gh.protection(200, ruleset=None)
        w.seed(_mcp_file("docs"), "add docs")
        pin(w, "claude", "docs", "pinned-only")
        # 14: the first read answers before the (held) git reads, with no
        # MCP rows and `refreshing`
        slow.hold = hold
        t0 = time.perf_counter()
        first = integrations(w)
        first_s = time.perf_counter() - t0
        assert first["refreshing"] is True and first["mcp"] == []
        assert first_s < 0.5, first_s
        hold.set()
        slow.hold = None
        filled = refresh(w)
        assert {(r["name"], r["defined"]) for r in filled["mcp"]} == {
            ("docs", True), ("pinned-only", False)
        }  # fmt: skip
        # 13: warm reads: no git read, each under 500 ms while one takes 0.4 s
        calls = slow.calls
        times = []
        for _ in range(5):
            t0 = time.perf_counter()
            out = integrations(w)
            times.append(time.perf_counter() - t0)
        warm_git_reads = slow.calls - calls
        assert warm_git_reads == 0  # the work count: no git read per request
        assert max(times) < 0.5, times
        assert out["mcp"] == filled["mcp"]
        # 15: a server added on the default branch shows after Refresh
        w.seed(_mcp_file("docs", "db"), "add db")
        assert w.api("POST", "/api/integrations/refresh").status_code == 202
        settle(w)
        after = integrations(w)
        assert mcp_row(after, "db")["defined"] is True
        # 16: a failing read keeps the last rows and says why
        slow.boom = True
        assert w.call(mcp_snap(w).refresh) is False
        broken = integrations(w)
        assert broken["mcp"] == after["mcp"]
        assert broken["refresh_error"] == "an unexpected error (RuntimeError)"
        assert "git exploded" not in json.dumps(broken)
        w.record(
            "H3 the MCP definitions: a snapshot; reads never run git",
            first=[first["refreshing"], first["mcp"]],
            filled=sorted([r["name"], r["defined"]] for r in filled["mcp"]),
            git_reads_in_5_warm_reads=warm_git_reads,
            warm_reads_under_500ms=max(times) < 0.5,
            after_refresh=sorted([r["name"], r["defined"]] for r in after["mcp"]),
            failing=[broken["mcp"] == after["mcp"], broken["refresh_error"]],
        )
        write_world_artifact(w, "look_integrations", "mcp_snapshot")
    finally:
        hold.set()
        w.stop()


# end H3
