"""End-to-end M3c flow: accounts, GitHub repos and their failure paths.

What is real: the CLI (`cli.main`: `account login|check|list|disable|enable`,
`repo add`), `AccountProber` and `HealthMonitor` (startup and tick probes),
Core, `RunManager` (selection, cooldowns, "retry on another account", the
session copy program), the repo registry with a real `git clone`, RepoGuard,
the HTTP API, the orchestrator tools and the sandbox settings builder. What
is fake, only at external boundaries: `claude`, `codex` (it execs the
scripted fake app-server) and `gh` executables on PATH, a fake `lsattr`, a
local bare repo as the "GitHub remote" (git's own `insteadOf` in the temp
HOME), the agent runtime (`FakeRuntime`, whose session open can be held to
model a slow CLI start) and an injected clock (every Core's default clock,
also the CLI's). Times in the artifact come from that clock only.

Failure modes this flow exposes, by Review Focus:
1. The same login under two aliases is accepted, or a re-login into another
   account is silently adopted or never reaches the operator; an alias that
   needs a fix is still picked.
2. A weekly limit is treated as a short one (the account is hammered) or a
   5-hour limit locks an account for days; an absurd (year 2100), invalid
   ("Feb 30") or already-past reset time is taken at face value; a shorter
   limit shortens a longer one.
3. A hung or garbage `claude auth status` at startup or on the health tick
   blocks startup, the queue or the other probes, or disables the account.
4. "Retry on another account" loses the session (no copy, broken resume),
   moves without the operator's answer, moves to a refused account, moves
   twice on a double answer, lets a message sent during the move open a
   second session, or touches the old account's files; Codex gets a resume
   it cannot do instead of a handoff.
5. A hostile slug starts a process, two simultaneous adds both win, the
   comments in `repos_file` are lost, the running daemon does not see a repo
   added by the CLI, or a server-mode clone is usable before root ran its
   `chattr +i` steps.
Also: a 95%-used account is picked while another is free, a queued task
does not say why it waits, a fix line lacks `--config`, an override has no
warning, or a worker can see the GitHub token or the gh config dir.

The ordered transcript is compared with artifacts/m3c_flow.e2e.json; set
SWITCHBOARD_UPDATE_ARTIFACTS=1 to rewrite it after an intended change.
"""

import asyncio
import grp
import json
import os
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient

from switchboard import app as app_module
from switchboard import doctor
from switchboard.app import build
from switchboard.cli import main
from switchboard.config import load_config
from switchboard.core import repo_guard
from switchboard.core.account_health import AccountProber
from switchboard.core.service import Core
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.fake import FakeRuntime
from tests.e2e.test_m1_flow import H, Transcript
from tests.fakes.fake_codex import SERVER
from tests.test_worktrees import _ENV, make_repo
from tests.workflow_fixtures import user_wake_context

ARTIFACT = Path(__file__).parent / "artifacts" / "m3c_flow.e2e.json"
T0 = datetime(2026, 10, 5, 8, 0, tzinfo=UTC)  # a Monday
SID1 = "0b0f8c5e-6d0a-4a54-9d3a-4f9d2b0c1e11"
SID2 = "7d1e2f30-4a5b-4c6d-8e9f-a0b1c2d3e4f5"
WEEKLY = "Weekly limit reached ∙ resets Oct 9, 9am (UTC)"
FIVE_HOUR = "5-hour limit reached ∙ resets 1pm (UTC)"
# Codex usage windows reset after every time this flow reaches.
RESETS_AT = int(datetime(2026, 10, 10, tzinfo=UTC).timestamp())
PROBE_TIMEOUT = 3

CLAUDE = """#!@PY@
import json, os, sys, time
d = os.environ["CLAUDE_CONFIG_DIR"]
state = os.path.join(d, ".claude.json")
mode_path = os.path.join(d, "fake_mode")
mode = open(mode_path).read().strip() if os.path.exists(mode_path) else ""
args = sys.argv[1:3]
if args == ["auth", "login"]:
    uuid = open(os.path.join(d, "next_uuid")).read().strip()
    with open(state, "w") as fh:
        json.dump({"oauthAccount": {"accountUuid": uuid}}, fh)
elif args == ["auth", "status"]:
    if mode == "hang":
        time.sleep(3600)
    if mode == "garbage":
        print("<html>502 Bad Gateway</html>")
        sys.exit(0)
    print(json.dumps({"loggedIn": os.path.exists(state), "subscriptionType": "max"}))
elif args[:1] == ["-p"]:  # 084: the real request of check and login
    ok = os.path.exists(state) and mode != "dead"
    print(json.dumps({"is_error": not ok, "result": "OK" if ok else "Not logged in"}))
    sys.exit(0 if ok else 1)
else:
    sys.exit(2)
"""
CODEX = """#!@PY@
import os, runpy, sys
if sys.argv[1:2] == ["login"]:
    with open(os.path.join(os.environ["CODEX_HOME"], "auth.json"), "w") as fh:
        fh.write("{}")
    sys.exit(0)
sys.argv = [@SERVER@]
runpy.run_path(@SERVER@, run_name="__main__")
"""
GH = """#!@PY@
import json, sys
a = sys.argv[1:]
if a[:2] == ["auth", "status"]:
    print("Logged in to github.com account octo")
elif a[:2] == ["api", "user/orgs"]:
    print("[]")
elif a[:2] == ["repo", "list"]:
    def row(slug, vis):
        return {"nameWithOwner": slug, "visibility": vis,
                "defaultBranchRef": {"name": "main"}, "isArchived": False}
    print(json.dumps([row("octo/app", "PRIVATE"), row("octo/lib", "PUBLIC")]))
elif a[:2] == ["auth", "git-credential"]:
    sys.stdin.read()
    print("username=x-access-token")
    print("password=e2e-token")
else:
    sys.exit(2)
"""
# `lsattr -d PATH` on a file without the immutable flag (root has not run
# `chattr +i` yet).
LSATTR = '#!/bin/sh\necho "--------------e------- $2"\n'


class Clock:
    """The injected clock: every Core created in this test reads it."""

    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class HeldRuntime(FakeRuntime):
    """FakeRuntime whose next session open can be held, as a real CLI that is
    slow to start: the test sends messages and answers meanwhile."""

    def __init__(self) -> None:
        super().__init__()
        self.hold: asyncio.Event | None = None
        self.waiting: asyncio.Event | None = None
        self.opening: tuple[Any, str] | None = None
        self.entered = threading.Event()

    async def resume(self, spec: Any, prompt: str) -> None:
        if self.hold is not None:
            self.waiting, self.hold = self.hold, None
            self.opening = (spec, prompt)
            self.entered.set()
            await self.waiting.wait()
        await super().resume(spec, prompt)


def script(path: Path, body: str) -> None:
    path.write_text(body.replace("@PY@", sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def codex_script(home: Path, email: str, weekly_used: int) -> None:
    home.mkdir(parents=True, exist_ok=True)

    def window(used: int, minutes: int) -> dict[str, int]:
        return {
            "usedPercent": used,
            "windowDurationMins": minutes,
            "resetsAt": RESETS_AT,
        }

    data = {
        "account": {
            "account": {"type": "chatgpt", "email": email, "planType": "pro"},
            "requiresOpenaiAuth": False,
        },
        "rate_limits": {
            "rateLimits": {
                "primary": window(10, 300),
                "secondary": window(weekly_used, 10080),
            }
        },
    }
    (home / "fake_script.json").write_text(json.dumps(data))


def wait_for(check: Callable[[], Any], what: str, seconds: float = 30.0) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.strip()]


def test_m3c_flow(tmp_path: Path, monkeypatch, capsys) -> None:
    tr = Transcript(tmp_path)
    clock = Clock(T0)
    # The injected clock: Core's default, so the daemon's Core and every CLI
    # Core (account / repo commands) share it.
    monkeypatch.setattr(Core.__init__, "__defaults__", (clock,))
    # The ticks run often, so a test never waits seconds for them; the
    # health check still runs only when the injected clock passed the
    # interval since the last one.
    monkeypatch.setattr(app_module, "TICK_SECONDS", 0.1)
    monkeypatch.setattr(app_module, "HEALTH_TICK_SECONDS", 0.1)

    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    gh_dir, state = tmp_path / "gh", tmp_path / "state"
    for d in (bin_dir, home, home / "Repos", gh_dir, state, tmp_path / "src"):
        d.mkdir()
    gh_dir.chmod(0o700)
    script(bin_dir / "claude", CLAUDE)
    script(bin_dir / "codex", CODEX.replace("@SERVER@", repr(str(SERVER))))
    script(bin_dir / "gh", GH)
    script(bin_dir / "lsattr", LSATTR)
    for name in ("app", "lib"):  # the "GitHub remote": bare repos behind insteadOf
        src = tmp_path / "src" / name
        make_repo(src)
        remote = tmp_path / "remotes" / "octo" / f"{name}.git"
        remote.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--bare", str(src), str(remote)],
            check=True,
            capture_output=True,
            env=_ENV,
        )
    (home / ".gitconfig").write_text(
        f'[url "file://{tmp_path}/remotes/"]\n\tinsteadOf = https://github.com/\n'
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GH_TOKEN", "leak-me")  # must never reach a worker
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    aliases = ("claude-a", "claude-b", "claude-c", "codex-a", "codex-b")
    acc = {a: tmp_path / "accounts" / a for a in aliases}
    for d in acc.values():
        d.mkdir(parents=True)
    settings = {
        "db_path": str(state / "sb.db"),
        "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com",
        "max_concurrent_runs": 8,
        "stall_minutes": 100000,
        # Pair Task 18: nor a "never started" session when the injected clock
        # jumps (the tick runs on wall time, between the test's own steps)
        "heartbeat": {"session_start_seconds": 1500},
        "repos_root": str(home / "Repos"),
        "repos_file": str(state / "repos.yaml"),
        "gh_config_dir": str(gh_dir),
        "dashboard_dir": str(tmp_path / "no-dashboard"),
        "health_interval_minutes": 60,
        "probe_timeout_seconds": PROBE_TIMEOUT,
        # P1 Task 6: this flow is the operator's "retry on another account"
        "auto_move_on_limit": False,
    }
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(settings))
    accounts_yaml = [
        {"alias": a, "provider": a.split("-")[0], "config_dir": str(acc[a])}
        for a in aliases
    ]
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": accounts_yaml}))
    repos_file = state / "repos.yaml"
    repos_file.write_text(
        "# Repos Switchboard may touch. Hand edits are fine; `repo add` appends.\n"
        "# (this comment must survive every add)\n"
        "repos: []  # none yet\n"
    )
    codex_script(acc["codex-a"], "a@codex.test", weekly_used=95)
    codex_script(acc["codex-b"], "b@codex.test", weekly_used=20)

    def cli(*argv: str) -> tuple[int, Any]:
        code = main([*argv, "--config", str(cfg)])
        return code, capsys.readouterr()

    # ---------------- 1. login helper (CLI, no daemon) ----------------
    # Review Focus 1: the same Anthropic login under two aliases.
    (acc["claude-a"] / "next_uuid").write_text("uuid-A")
    (acc["claude-b"] / "next_uuid").write_text("uuid-A")  # signed in already
    (acc["claude-c"] / "next_uuid").write_text("uuid-C")
    code_a, _ = cli("account", "login", "claude-a")
    code_dup, dup = cli("account", "login", "claude-b")
    _, listed_dup = cli("account", "list", "--json")
    (acc["claude-b"] / "next_uuid").write_text("uuid-B")
    code_b, _ = cli("account", "login", "claude-b")
    code_c, _ = cli("account", "login", "claude-c")
    code_xa, _ = cli("account", "login", "codex-a")
    code_xb, _ = cli("account", "login", "codex-b")
    _, listed = cli("account", "list", "--json")
    dup_status = {r["alias"]: r["status"] for r in json.loads(listed_dup.out)}
    after = {r["alias"]: r["status"] for r in json.loads(listed.out)}
    tr.add(
        "1 login helper refuses a duplicate login",
        exit_codes={
            "claude-a": code_a,
            "claude-b same login": code_dup,
            "claude-b relogin": code_b,
            "claude-c": code_c,
            "codex-a": code_xa,
            "codex-b": code_xb,
        },
        duplicate_output=lines(dup.out)[1:],
        claude_b_while_duplicate=dup_status["claude-b"],
        statuses_after_relogin=after,
    )
    assert (code_a, code_dup, code_b, code_c, code_xa, code_xb) == (0, 1, 0, 0, 0, 0)
    assert dup_status["claude-b"] == "duplicate login"
    assert set(after.values()) == {"ready"}

    # ---------------- 2. daemon startup with a hung probe ----------------
    # Review Focus 3: claude-c's `claude auth status` hangs at startup.
    (acc["claude-c"] / "fake_mode").write_text("hang")
    config = load_config(cfg)
    claude_rt, codex_rt = HeldRuntime(), FakeRuntime()
    runtimes = {"claude": claude_rt, "codex": codex_rt}
    app, manager = build(
        config, runtimes=runtimes, prober=AccountProber(config), environ={}
    )
    core = manager.core
    started = time.monotonic()
    with TestClient(app) as client:
        entered_in = time.monotonic() - started

        def call(fn: Callable[..., Any], *args: Any) -> Any:
            """On the app's loop: Core has one connection, used there only."""
            return client.portal.call(fn, *args)

        def get(path: str, **kw: Any) -> Any:
            return client.get(path, headers=H, **kw).json()

        def post(path: str, body: Any = None) -> Any:
            return client.post(path, headers=H, json=body)

        def rows() -> dict[str, dict[str, Any]]:
            return {a["alias"]: a for a in get("/api/accounts")["accounts"]}

        def health(row: dict[str, Any]) -> dict[str, Any]:
            keys = ("status", "fix", "fix_warning", "health", "usable")
            # The stored detail is cut at 300 characters, after the temp
            # path in its fix line: only the part before that line is stable.
            detail = (row["health_detail"] or "").split("; fix:")[0]
            return {**{k: row[k] for k in keys}, "health_detail": detail}

        def first_run(task_id: str) -> dict[str, Any]:
            return get(f"/api/tasks/{task_id}")["runs"][0]

        def run_events(run_id: str, *kinds: str) -> list[dict[str, Any]]:
            events = call(core.events_for, "run", run_id)
            return [
                {k: v for k, v in e.items() if k != "at"}
                for e in events
                if e["kind"] in kinds
            ]

        def cooldown(alias: str) -> list[str | None]:
            row = rows()[alias]
            return [row["cooldown_kind"], row["cooldown_until"]]

        monitor = app.state.health
        # The API answers while the startup check still waits for claude-c.
        during = [rows()["claude-c"]["health"], monitor._last is None]
        wait_for(lambda: monitor._last is not None, "the startup health check")
        boot = rows()
        tr.add(
            "2 startup is not blocked by a hung probe",
            claude_c_health_and_check_running_at_first_request=during,
            accounts={a: health(r) for a, r in boot.items()},
            codex_usage={
                a: [[w["kind"], w["used_percent"]] for w in boot[a]["usage"]]
                for a in ("codex-a", "codex-b")
            },
            config_dir_in_api="config_dir" in json.dumps(boot),
        )
        assert entered_in < PROBE_TIMEOUT and during == ["ok", True]
        assert boot["claude-c"]["health"] == "error" and boot["claude-c"]["usable"]
        assert boot["claude-c"]["status"] == "probe error"
        (acc["claude-c"] / "fake_mode").write_text("")

        # ---------------- 3. drift: a re-login into another account ----------
        clock.at = T0 + timedelta(minutes=1)
        (acc["claude-a"] / "next_uuid").write_text("uuid-OTHER")
        subprocess.run(
            [str(bin_dir / "claude"), "auth", "login"],
            env={"PATH": os.environ["PATH"], "CLAUDE_CONFIG_DIR": str(acc["claude-a"])},
            check=True,
        )
        drift = post("/api/accounts/claude-a/check").json()
        notices = [m["text"] for m in get("/api/conversation")["messages"]]
        code_none, none = cli("account", "check", "claude-b", "--accept-login")
        code_acc, accepted = cli("account", "check", "claude-a", "--accept-login")
        tr.add(
            "3 a changed login is flagged until --accept-login",
            drift=health(drift),
            notices=notices,
            accept_without_change=[code_none, lines(none.err)],
            accept=[code_acc, lines(accepted.out)],
            after=health(rows()["claude-a"]),
        )
        assert drift["status"] == "login changed" and not drift["usable"]
        assert drift["fix"].endswith(f"--accept-login --config {cfg}")
        assert code_acc == 0 and rows()["claude-a"]["status"] == "ready"

        # ---------------- 4. GitHub repos (Review Focus 5) ----------------
        def clone_events(alias: str) -> list[str]:
            return [
                e["kind"]
                for e in call(core.events_for, "repo", alias)
                if e["kind"] == "repo.clone_started"
            ]

        picker = get("/api/github/repos")["repos"]
        hostile = {
            s: post("/api/repos", {"slug": s}).status_code
            for s in ("../x", "octo/app --upload-pack=touch", "-x/y", "octo/..")
        }
        code_hostile, out_hostile = cli("repo", "add", "octo/app;touch pwned")
        nothing_started = sorted(os.listdir(home / "Repos")) == []
        posted = post("/api/repos", {"slug": "octo/app"})
        again = post("/api/repos", {"slug": "octo/app"})
        wait_for(lambda: clone_events("app"), "the API clone to start")
        code_race, race = cli("repo", "add", "octo/app")
        status = wait_for(
            lambda: (s := get("/api/repos/app/add-status"))["state"] != "cloning" and s,
            "the API add",
        )
        code_lib, lib = cli("repo", "add", "octo/lib")
        wait_for(
            lambda: "lib" in [r["alias"] for r in get("/api/repos")],
            "the daemon's tick to load the CLI's repo",
        )
        picked = get("/api/github/repos", params={"refresh": "true"})["repos"]
        on_lib = post("/api/tasks", {"title": "Docs", "repo": "lib"})

        async def to_user(text: str) -> None:
            pass

        # M4 final security review (I2), a deliberate change: these calls
        # model the user's own request (starts need a user-message wake).
        tools = OrchestratorTools(manager, to_user, wake=user_wake_context())
        tool_status = json.loads(call(tools.status, {})["content"][0]["text"])
        unknown = call(tools.create_task, {"title": "X", "repo": "octo-web"})
        backups = [p for p in os.listdir(state) if p.startswith("repos.yaml.bak-")]
        tr.add(
            "4 repos are registered from the API and the CLI",
            picker_before=[
                [r["slug"], r["visibility"], r["registered"]] for r in picker
            ],
            hostile_slugs=hostile,
            hostile_cli=[code_hostile, lines(out_hostile.err)],
            hostile_started_nothing=nothing_started,
            api_add=[posted.status_code, posted.json()],
            same_slug_again=again.status_code,
            cli_add_same_repo_meanwhile=[
                code_race,
                "already registered" in race.err,
            ],
            api_add_status=status,
            cli_add_other_repo=[code_lib, lines(lib.out)],
            daemon_repos=[r["alias"] for r in get("/api/repos")],
            picker_after=[[r["slug"], r["registered"], r["alias"]] for r in picked],
            task_on_cli_repo=on_lib.status_code,
            orchestrator_repos=tool_status["repos"],
            orchestrator_unknown_repo=[
                unknown.get("is_error"),
                unknown["content"][0]["text"],
            ],
            repos_file=repos_file.read_text(),
            repos_file_backups=len(backups),
            repos_root=sorted(os.listdir(home / "Repos")),
        )
        assert set(hostile.values()) == {422} and code_hostile == 1
        assert nothing_started
        assert posted.status_code == 202 and again.status_code == 409
        assert code_race == 1 and "already registered" in race.err
        assert status["state"] == "added" and code_lib == 0
        assert repos_file.read_text().startswith("# Repos Switchboard may touch.")
        assert sorted(os.listdir(home / "Repos")) == ["app", "lib"]
        assert on_lib.status_code == 201 and unknown["is_error"] is True

        # ---------------- 5. usage-aware pick, waiting note, Codex handoff -----
        def review(title: str) -> Any:
            return post(
                "/api/tasks",
                {"title": title, "repo": "app", "mode": "review", "start": True},
            )

        c1 = review("Review A").json()
        c2 = review("Review B").json()
        c3 = review("Review C")
        r1, r2 = first_run(c1["id"]), first_run(c2["id"])
        for n, (t, r) in enumerate(((c1, r1), (c2, r2)), 1):
            tr.alias(t["id"], f"t_review{n}")
            tr.alias(r["id"], f"r_review{n}")
        tr.alias(c3.json()["id"], "t_review3")
        chosen = {
            "first": run_events(r1["id"], "run.account_chosen"),
            "second": run_events(r2["id"], "run.account_chosen"),
        }
        tr.add(
            "5a codex: the 95%-used account is passed over while another is free",
            first_account=r1["account"],
            second_account=r2["account"],
            account_chosen=chosen,
            third=[c3.status_code, c3.json()["status"], c3.json()["note"]],
        )
        assert (r1["account"], r2["account"]) == ("codex-b", "codex-a")
        assert c3.status_code == 201 and c3.json()["status"] == "queued"

        # Codex cannot resume a thread on another account: a handoff.
        post(f"/api/tasks/{c3.json()['id']}/close", {"status": "cancelled"})
        call(manager.turn_finished, r1["id"], "Reviewed src/; two files left")
        post(f"/api/runs/{r2['id']}/stop")
        call(manager.failed, r1["id"], "rate_limit", "You've hit your usage limit.")
        q = call(core.pending_question_for, r1["id"])
        answered = post(
            f"/api/questions/{q.id}/answer",
            {"answer": {"action": "retry_other_account", "account": "codex-a"}},
        )
        spec, prompt = codex_rt.resumed[-1]
        tr.add(
            "5b codex: retry on another account is a handoff",
            question_actions=q.body["actions"],
            other_accounts=q.body["other_accounts"],
            limit_kind=q.body["limit"]["kind"],
            answer=answered.status_code,
            run_account=first_run(c1["id"])["account"],
            switched=run_events(r1["id"], "run.account_switched"),
            resumed_on=str(spec.config_dir),
            resumed_session=spec.session_id,
            prompt_restates_task="Review A" in prompt,
            prompt_quotes_summary="> Reviewed src/; two files left" in prompt,
            prompt_says_no_memory="You start with no memory" in prompt,
        )
        assert first_run(c1["id"])["account"] == "codex-a"
        assert spec.config_dir == acc["codex-a"] and spec.session_id is None
        post(f"/api/runs/{r1['id']}/stop")

        # ---------------- 6. retry on another account (Claude) ----------------
        t1 = post("/api/tasks", {"title": "Fix login", "repo": "app", "start": True})
        t1 = t1.json()
        run1 = first_run(t1["id"])
        rid1 = run1["id"]
        tr.alias(t1["id"], "t1")
        tr.alias(rid1, "r1")
        project = acc["claude-a"] / "projects" / "-wt-app-t1"
        (project / SID1 / "tool-results").mkdir(parents=True)
        transcript = project / f"{SID1}.jsonl"
        transcript.write_text('{"type":"user","message":"Fix login"}\n')
        (project / SID1 / "tool-results" / "r1.txt").write_text("ok\n")
        call(manager.session_started, rid1, SID1)
        call(manager.failed, rid1, "rate_limit", WEEKLY)
        q1 = call(core.pending_question_for, rid1)
        tr.add(
            "6a a weekly limit: weekly cooldown, other accounts offered",
            account=run1["account"],
            cooldown=cooldown("claude-a"),
            actions=q1.body["actions"],
            other_accounts=q1.body["other_accounts"],
            limit=q1.body["limit"],
            moved_before_answer=first_run(t1["id"])["account"] != "claude-a",
        )
        assert run1["account"] == "claude-a"
        assert cooldown("claude-a")[0] == "weekly"

        # The chosen target is disabled before the answer: refused, asked again.
        code_dis, _ = cli("account", "disable", "claude-c", "--reason", "borrowed")
        refused = post(
            f"/api/questions/{q1.id}/answer",
            {"answer": {"action": "retry_other_account", "account": "claude-c"}},
        )
        q2 = call(core.pending_question_for, rid1)
        tr.add(
            "6b a refused target gets a new question with the other accounts",
            disable_exit=code_dis,
            answer=refused.status_code,
            refusal=run_events(rid1, "run.account_switch_refused"),
            account=first_run(t1["id"])["account"],
            new_question=[q2.body["error_kind"], q2.body["detail"]],
            new_actions=q2.body["actions"],
            new_other_accounts=q2.body["other_accounts"],
        )
        assert first_run(t1["id"])["account"] == "claude-a"
        assert q2.body["other_accounts"] == ["claude-b"]

        # Move to claude-b while its session open is held: a second answer
        # and a message arrive during the move.
        def hold() -> None:
            claude_rt.hold = asyncio.Event()

        call(hold)
        results: dict[str, Any] = {}

        def answer_b() -> None:
            results["first"] = post(
                f"/api/questions/{q2.id}/answer",
                {"answer": {"action": "retry_other_account", "account": "claude-b"}},
            )

        worker = threading.Thread(target=answer_b)
        worker.start()
        assert claude_rt.entered.wait(30), "the move never opened a session"
        second = post(
            f"/api/questions/{q2.id}/answer",
            {"answer": {"action": "retry_other_account", "account": "claude-b"}},
        )
        steer = post(f"/api/runs/{rid1}/send", {"text": "Also check the README"})
        sent_during = [s for s in claude_rt.sent if s[0] == rid1]
        assert claude_rt.opening is not None  # the open the move is holding
        held_spec, held_prompt = claude_rt.opening
        assert claude_rt.waiting is not None
        call(claude_rt.waiting.set)
        worker.join(30)
        copied = acc["claude-b"] / "projects" / "-wt-app-t1" / f"{SID1}.jsonl"
        moved = first_run(t1["id"])
        tr.add(
            "6c retry on another account copies the session and resumes it",
            answer=results["first"].status_code,
            second_answer=second.status_code,
            message_during_move=steer.status_code,
            delivered_during_move=len(sent_during),
            delivered_after_move=[
                [text, mode] for r, text, mode in claude_rt.sent if r == rid1
            ],
            account=moved["account"],
            session_kept=moved["session_id"] == SID1,
            switched=run_events(rid1, "run.account_switched"),
            resumed_on=str(held_spec.config_dir),
            resumed_session=held_spec.session_id,
            resume_prompt=held_prompt,
            copy=copied.read_text(),
            copy_side_dir=sorted(os.listdir(copied.parent / SID1 / "tool-results")),
            original=transcript.read_text(),
            original_side_dir=sorted(os.listdir(project / SID1 / "tool-results")),
        )
        assert results["first"].status_code == 200 and second.status_code == 409
        assert len(run_events(rid1, "run.account_switched")) == 1
        assert sent_during == [] and moved["account"] == "claude-b"
        assert copied.read_text() == transcript.read_text()
        assert held_spec.config_dir == acc["claude-b"]
        assert claude_rt.resumed[-1][0] is held_spec  # the held open finished

        # ---------------- 6d restate fallback ----------------
        # The old account has no transcript for the session: the task is
        # restated on the new account (no broken --resume).
        code_en, enabled = cli("account", "enable", "claude-c")
        post(f"/api/runs/{rid1}/stop")
        t2 = post("/api/tasks", {"title": "Add tests", "repo": "app", "start": True})
        t2 = t2.json()
        run2 = first_run(t2["id"])
        rid2 = run2["id"]
        tr.alias(t2["id"], "t2")
        tr.alias(rid2, "r2")
        call(manager.session_started, rid2, SID2)
        call(manager.failed, rid2, "rate_limit", FIVE_HOUR)
        q3 = call(core.pending_question_for, rid2)
        # No account named: Telegram's answer, "the best other account".
        restated = post(
            f"/api/questions/{q3.id}/answer",
            {"answer": {"action": "retry_other_account"}},
        )
        spec2, prompt2 = claude_rt.resumed[-1]
        task_part, _, handoff_part = prompt2.partition("You are continuing")
        tr.add(
            "6d no transcript in the old account: the task is restated",
            enable=[code_en, lines(enabled.out)],
            account=run2["account"],
            cooldown=cooldown(run2["account"]),
            limit=q3.body["limit"],
            other_accounts=q3.body["other_accounts"],
            answer=restated.status_code,
            not_copied=run_events(rid2, "run.session_not_copied"),
            switched=run_events(rid2, "run.account_switched"),
            account_now=first_run(t2["id"])["account"],
            resumed_on=str(spec2.config_dir),
            resumed_session=spec2.session_id,
            prompt_restates_task="Add tests" in task_part,
            prompt_is_a_handoff="You start with no memory" in handoff_part,
        )
        assert run2["account"] == "claude-b" and code_en == 0
        assert cooldown("claude-b")[0] == "session"
        assert first_run(t2["id"])["account"] == "claude-c"
        assert spec2.session_id is None and "Add tests" in task_part

        # ---------------- 6e cooldown rules (Review Focus 2) ----------------
        # The operator retries on the same account each time; every limit
        # message goes through the real parse and the extend-only store.
        limits = [
            (
                "an invalid date (Feb 30)",
                "5-hour limit reached ∙ resets Feb 30, 3pm (UTC)",
                0,
            ),
            ("a year-2100 epoch", "Claude AI usage limit reached|4102444800", 10),
            ("7am, already past today", "5-hour limit reached ∙ resets 7am (UTC)", 0),
            ("weekly", WEEKLY, 0),
            ("a 5-hour limit after the weekly one", FIVE_HOUR, 0),
        ]
        seen = []
        last_q = None

        # gate: since Pair Task 11 a limit whose reset is known, with no other
        # account free, is a quiet wait (no question): the cooldown store's
        # rules are the same either way, and the record says which it was
        def limit_waits(run_id: str) -> list[dict]:
            events = call(core.events_for, "run", run_id)
            return [e for e in events if e["kind"] == "run.limit_wait"]

        def wait_ended(run_id: str) -> list[dict]:
            events = call(core.events_for, "run", run_id)
            return [e for e in events if e["kind"] == "run.limit_wait_ended"]

        for label, text, later in limits:
            if last_q is not None:
                again = post(
                    f"/api/questions/{last_q.id}/answer",
                    {"answer": {"action": "retry"}},
                )
                assert again.status_code == 200
            elif seen:
                # 057 D3: a failure while the run waits for a reset is the
                # wait's own close, ignored; the operator's message reopens
                # the session, which ends the wait, and the next limit is new
                ended = len(wait_ended(rid2))
                sent = post(f"/api/runs/{rid2}/send", {"text": "carry on"})
                assert sent.status_code == 200
                wait_for(lambda n=ended: len(wait_ended(rid2)) > n, "the wait to end")
            clock.at += timedelta(minutes=later)
            before = len(limit_waits(rid2))
            call(manager.failed, rid2, "rate_limit", text)
            last_q = call(core.pending_question_for, rid2)
            waits = limit_waits(rid2)
            # exactly one of the two: a question, or a new quiet wait
            assert (last_q is None) == (len(waits) > before), label
            seen.append(
                {
                    "limit": label,
                    "now": clock.at.isoformat(),
                    "cooldown": cooldown("claude-c"),
                    "question_limit": last_q.body["limit"] if last_q else None,
                    "waits_until": waits[-1]["until"] if last_q is None else None,
                }
            )
        tr.add("6e cooldowns: weekly vs 5-hour, bad times, extend only", limits=seen)
        assert [x["cooldown"][0] for x in seen] == [
            "session",
            "session",
            "session",
            "weekly",
            "weekly",
        ]
        assert seen[-1]["cooldown"] == seen[-2]["cooldown"]

        # ---------------- 6f every Claude account cooling: tasks wait ---------
        t3 = post("/api/tasks", {"title": "Bump deps", "repo": "app", "start": True})
        t4 = call(
            tools.create_task,
            {"title": "Triage CI", "repo": "app", "start": True},
        )
        t4p = json.loads(t4["content"][0]["text"])
        t3id = t3.json()["id"]
        tr.alias(t3id, "t3")
        tr.alias(t4p["task_id"], "t4")

        def waits(task_id: str) -> list[Any]:
            events = call(core.events_for, "task", task_id)
            return [e["reasons"] for e in events if e["kind"] == "task.no_capacity"]

        tr.add(
            "6f every account cooling: the task is queued and says why",
            api=[t3.status_code, t3.json()["status"], t3.json()["note"]],
            orchestrator=[t4p["status"], t4p["note"]],
            no_capacity=waits(t3id)[-1],
        )
        assert t3.json()["status"] == "queued" and t4p["status"] == "queued"
        assert "claude-b: session cooldown until" in t3.json()["note"]

        # ---------------- 7 the tick: garbage and hung probes ----------------
        # Review Focus 3 on the tick; claude-b's 5-hour cooldown ends, so the
        # queue starts the waiting task on it while its probe still hangs.
        (acc["claude-a"] / "fake_mode").write_text("garbage")
        (acc["claude-b"] / "fake_mode").write_text("hang")
        t7 = T0 + timedelta(hours=5, minutes=1)
        clock.at = t7
        run3 = wait_for(
            lambda: get(f"/api/tasks/{t3id}")["runs"], "the queued task to start"
        )[0]
        tr.alias(run3["id"], "r3")
        wait_for(lambda: monitor._last == t7, "the tick's health check")
        view = rows()
        tr.add(
            "7 a garbage or hung probe on the tick neither blocks nor disables",
            queued_task_started_on=run3["account"],
            other_task=[
                get(f"/api/tasks/{t4p['task_id']}")["status"],
                waits(t4p["task_id"])[-1],
            ],
            claude_a=health(view["claude-a"]),
            claude_b=health(view["claude-b"]),
            claude_a_cooldown=cooldown("claude-a"),
        )
        assert run3["account"] == "claude-b"
        assert view["claude-a"]["health"] == view["claude-b"]["health"] == "error"
        assert view["claude-a"]["usable"] and view["claude-b"]["usable"]
        for alias in ("claude-a", "claude-b"):
            (acc[alias] / "fake_mode").write_text("")

        # ---------------- 8 account health over the API and the CLI -----------
        final = rows()
        code_list, listed_final = cli("account", "list")
        tr.add(
            "8 account health with fix lines, --config and override warnings",
            accounts={
                a: {**health(r), "cooldown": [r["cooldown_kind"], r["cooldown_until"]]}
                for a, r in final.items()
            },
            cli_list=[code_list, lines(listed_final.out)],
        )
        assert final["claude-a"]["fix"].endswith(f"--clear-cooldown --config {cfg}")
        assert final["claude-a"]["fix_warning"]

        # ---------------- 8b workers never see GitHub ----------------
        opts = ClaudeRuntime.for_config(config, home=home).isolation(
            acc["claude-a"], None
        )
        fs = opts["sandbox"]["filesystem"]
        tr.add(
            "8b a worker sees no GitHub token and cannot read the gh dir",
            gh_token=opts["env"].get("GH_TOKEN"),
            gh_config_dir=opts["env"].get("GH_CONFIG_DIR"),
            deny_read_has_gh_dir=str(gh_dir) in fs["denyRead"],
            deny_read_has_home=str(home) in fs["denyRead"],
            allow_read_has_clone=str(home / "Repos" / "app") in fs.get("allowRead", []),
        )
        assert opts["env"]["GH_TOKEN"] == "" and opts["env"]["GH_CONFIG_DIR"] == ""

    manager.core.conn.close()

    # ---------------- 9 server mode: a clone waits for root ----------------
    # A second daemon, server mode (worker_user set) on "Linux": the clone is
    # hardened as the daemon user, but `lsattr` says root has not run
    # `chattr +i` yet, so the add reports needs_root and no task starts on it.
    monkeypatch.setattr(repo_guard, "PLATFORM", "linux")
    monkeypatch.setattr(doctor, "LSATTR", str(bin_dir / "lsattr"))
    srv = tmp_path / "srv"
    for d in (srv / "cfg", srv / "state", srv / "repos", srv / "acct"):
        d.mkdir(parents=True)
    (srv / "repos").chmod(0o750)
    server_settings = {
        "db_path": str(srv / "state" / "sb.db"),
        "worktree_root": str(srv / "wt"),
        "tailscale_login": "me@example.com",
        "worker_user": "sbworker",
        "worker_cli": str(bin_dir / "claude-worker"),
        "worker_group": grp.getgrgid(os.getgid()).gr_name,
        "repos_root": str(srv / "repos"),
        "repos_file": str(srv / "state" / "repos.yaml"),
        "gh_config_dir": str(gh_dir),
        "dashboard_dir": str(tmp_path / "no-dashboard"),
    }
    (srv / "cfg" / "switchboard.yaml").write_text(yaml.safe_dump(server_settings))
    server_account = {
        "alias": "claude-s",
        "provider": "claude",
        "config_dir": str(srv / "acct"),
    }
    (srv / "cfg" / "accounts.yaml").write_text(
        yaml.safe_dump({"accounts": [server_account]})
    )
    config2 = load_config(srv / "cfg")
    app2, manager2 = build(config2, runtimes={"claude": FakeRuntime()}, environ={})
    with TestClient(app2) as client2:
        added = client2.post("/api/repos", headers=H, json={"slug": "octo/app"})
        status2 = wait_for(
            lambda: (
                (s := client2.get("/api/repos/app/add-status", headers=H).json())[
                    "state"
                ]
                != "cloning"
                and s
            ),
            "the server-mode add",
        )
        task = client2.post(
            "/api/tasks",
            headers=H,
            json={"title": "T", "repo": "app", "start": True},
        )
        tr.add(
            "9 server mode: a new clone waits for root's chattr +i",
            api_add=added.status_code,
            add_status=status2,
            repos_file=(srv / "state" / "repos.yaml").read_text(),
            task_start=[task.status_code, task.json()["detail"]],
        )
        assert added.status_code == 202 and status2["state"] == "needs_root"
        assert task.status_code == 409 and "chattr +i" in task.json()["detail"]
    manager2.core.conn.close()

    rendered = json.dumps(tr.steps, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        ARTIFACT.write_text(rendered)
    assert rendered == ARTIFACT.read_text()
