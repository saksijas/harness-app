"""Account probes (M3c Task 2): `claude auth status --json` and Codex
`account/read` + `account/rateLimits/read`, each under a timeout.

Failure modes pinned here (written before the code):
1. A hung `claude auth status` (or a grandchild holding its stdout) blocks the
   probe forever: it must come back as `error` within the timeout and its
   whole process group must be gone, also when the caller cancels the probe.
2. A flaky probe marks an account as needing re-login: only a definite "not
   logged in" (`loggedIn: false`, or a failing exit that says so) is `auth`;
   garbage, an empty reply, a JSON object without `loggedIn` or a missing
   binary is `error`.
3. The fingerprint read throws (`.claude.json` missing, malformed, no
   `oauthAccount`): the probe must stay `ok` with `fingerprint=None`.
4. Server mode reads sbworker's config dir directly (permission denied) or
   leaks a SWITCHBOARD_* secret into the probe's environment: status and
   fingerprint go through worker_cli with an allowlisted env; a wrapper that
   prints more than one line is not taken as a fingerprint.
5. A Codex app-server that never answers `account/read` is bounded by the
   timeout; one that crashes at start is `error`.
6. `account/rateLimits/read` failing (API-key accounts) turns an ok login
   into an error: it must stay `ok` with no windows.
7. Hostile or odd rate-limit data (a bool or absurd `resetsAt`, a string
   `usedPercent`, a non-object `account`) crashes the probe: windows are
   skipped or their reset dropped, the probe still answers.
8. Two probes run concurrently and one hangs: the other is not delayed.
"""

import asyncio
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from switchboard.config import AccountConfig, Config, Settings
from switchboard.core.account_health import (
    AccountProber,
    CmdResult,
    fingerprint_of,
    run_cmd,
    window_kind,
)
from tests.fakes.fake_codex import FakeCodex


def script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def make_config(tmp_path, claude_cli=None, **settings) -> Config:
    return Config(
        settings=Settings(
            db_path=tmp_path / "db",
            worktree_root=tmp_path / "wt",
            tailscale_login="me@example.com",
            claude_cli=claude_cli,
            **settings,
        ),
        accounts=[
            AccountConfig(
                alias="claude-a", provider="claude", config_dir=tmp_path / "ca"
            ),
            AccountConfig(
                alias="codex-a", provider="codex", config_dir=tmp_path / "xa"
            ),
        ],
        repos=[],
    )


def server(tmp_path, worker_cli=None) -> dict:
    """Server-mode settings (a codex account needs its own wrapper too)."""
    return {
        "worker_user": "sbworker",
        "worker_cli": worker_cli or tmp_path / "worker-cli",
        "codex_worker_user": "sbcodex",
        "codex_worker_cli": tmp_path / "codex-worker-cli",
    }


def acct(config, alias):
    return next(a for a in config.accounts if a.alias == alias)


def pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


async def wait_gone(pid: int, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if pid_gone(pid):
            return True
        await asyncio.sleep(0.05)
    return pid_gone(pid)


# --- Claude -----------------------------------------------------------------


async def test_claude_logged_in(tmp_path):
    cli = script(
        tmp_path / "claude",
        'import json;print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", '
        '"subscriptionType": "max"}))',
    )
    cfg = make_config(tmp_path, cli)
    (tmp_path / "ca").mkdir()
    (tmp_path / "ca" / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"accountUuid": "uuid-1"}})
    )
    r = await AccountProber(cfg).probe(acct(cfg, "claude-a"))
    assert (r.status, r.plan, r.fingerprint) == ("ok", "max", fingerprint_of("uuid-1"))


async def test_claude_probe_runs_auth_status_json_with_the_account_dir(tmp_path):
    log = tmp_path / "argv.json"
    cli = script(
        tmp_path / "claude",
        "import json,os,sys\n"
        f"open({str(log)!r},'w').write(json.dumps({{'argv': sys.argv[1:], "
        "'env': dict(os.environ)}))\n"
        "print(json.dumps({'loggedIn': True}))",
    )
    cfg = make_config(tmp_path, cli)
    os.environ["SWITCHBOARD_TELEGRAM_TOKEN"] = "do-not-leak"
    try:
        await AccountProber(cfg).probe(acct(cfg, "claude-a"))
    finally:
        del os.environ["SWITCHBOARD_TELEGRAM_TOKEN"]
    seen = json.loads(log.read_text())
    assert seen["argv"] == ["auth", "status", "--json"]
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "ca")
    assert not [k for k in seen["env"] if k.startswith("SWITCHBOARD")]


@pytest.mark.parametrize(
    "body,status",
    [
        ('import json;print(json.dumps({"loggedIn": False}))', "auth"),
        ('import sys;sys.stderr.write("Not logged in");sys.exit(1)', "auth"),
        ('print("garbage")', "error"),
        ("", "error"),
        ('import json;print(json.dumps({"hello": 1}))', "error"),
        ("import json;print(json.dumps([1, 2]))", "error"),
        # A crash that merely mentions login on a zero exit is not a logout.
        ('print("not logged in? retrying")', "error"),
        ('import sys;sys.stderr.write("network unreachable");sys.exit(1)', "error"),
    ],
)
async def test_claude_status_classification(tmp_path, body, status):
    cfg = make_config(tmp_path, script(tmp_path / "claude", body))
    assert (await AccountProber(cfg).probe(acct(cfg, "claude-a"))).status == status


async def test_missing_binary_is_error_not_auth(tmp_path):
    cfg = make_config(tmp_path, tmp_path / "no-such-claude")
    r = await AccountProber(cfg).probe(acct(cfg, "claude-a"))
    assert r.status == "error" and "cannot run" in r.detail


async def test_hung_probe_is_bounded(tmp_path):
    cfg = make_config(
        tmp_path, script(tmp_path / "claude", "import time;time.sleep(30)")
    )
    start = time.monotonic()
    r = await AccountProber(cfg, timeout=0.5).probe(acct(cfg, "claude-a"))
    assert r.status == "error" and "timed out" in r.detail
    assert time.monotonic() - start < 5


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{not json",
        json.dumps({}),
        json.dumps({"oauthAccount": {}}),
        json.dumps({"oauthAccount": "x"}),
        json.dumps([1]),
    ],
)
async def test_fingerprint_failures_do_not_fail_the_probe(tmp_path, content):
    cfg = make_config(
        tmp_path,
        script(
            tmp_path / "claude", 'import json;print(json.dumps({"loggedIn": True}))'
        ),
    )
    (tmp_path / "ca").mkdir()
    if content is not None:
        (tmp_path / "ca" / ".claude.json").write_text(content)
    r = await AccountProber(cfg).probe(acct(cfg, "claude-a"))
    assert (r.status, r.fingerprint) == ("ok", None)


async def test_server_mode_uses_worker_cli_for_status_and_fingerprint(tmp_path):
    calls = []

    async def runner(argv, env, timeout):
        calls.append((list(argv), dict(env)))
        if "--sb-fingerprint" in argv:
            return CmdResult(0, "uuid-9\n", "")
        return CmdResult(0, json.dumps({"loggedIn": True}), "")

    cfg = make_config(tmp_path, **server(tmp_path))
    os.environ["SWITCHBOARD_TELEGRAM_TOKEN"] = "do-not-leak"
    try:
        r = await AccountProber(cfg, runner).probe(acct(cfg, "claude-a"))
    finally:
        del os.environ["SWITCHBOARD_TELEGRAM_TOKEN"]
    assert r.fingerprint == fingerprint_of("uuid-9")
    assert [c[0] for c in calls] == [
        [str(tmp_path / "worker-cli"), "auth", "status", "--json"],
        [str(tmp_path / "worker-cli"), "--sb-fingerprint"],
    ]
    assert all(c[1]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "ca") for c in calls)
    assert not any("SWITCHBOARD" in k for c in calls for k in c[1])


@pytest.mark.parametrize(
    "result",
    [
        CmdResult(64, "", "bad dir"),
        CmdResult(0, "  \n", ""),
        CmdResult(0, "a\nb\n", ""),
        CmdResult(124, "", "", timed_out=True),
    ],
)
async def test_server_mode_bad_fingerprint_reply_is_none(tmp_path, result):
    async def runner(argv, env, timeout):
        if "--sb-fingerprint" in argv:
            return result
        return CmdResult(0, json.dumps({"loggedIn": True}), "")

    cfg = make_config(tmp_path, **server(tmp_path))
    r = await AccountProber(cfg, runner).probe(acct(cfg, "claude-a"))
    assert (r.status, r.fingerprint) == ("ok", None)


async def test_a_runner_that_raises_is_an_error_result(tmp_path):
    async def runner(argv, env, timeout):
        raise RuntimeError(f"boom {SECRETS[0]}")

    cfg = make_config(tmp_path)
    r = await AccountProber(cfg, runner).probe(acct(cfg, "claude-a"))
    assert (r.status, r.detail) == ("error", "probe crashed (RuntimeError)")


# Controller ruling (Task 1 review): Task 3 stores `detail` verbatim (only
# truncated) in the account row and an event, so a probe's detail is a fixed
# or parsed string, never the CLI's stdout/stderr or an exception message.
SECRETS = (
    "sk-ant-oat01-AAAAAAAAAAAAAAAAAAAAAAAA",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig",
)
LEAKY = f"import sys;sys.stderr.write({' '.join(SECRETS)!r});print({SECRETS[1]!r});"


@pytest.mark.parametrize(
    "tail",
    [
        "sys.exit(0)",  # garbage stdout, exit 0
        "sys.exit(1)",  # failing exit
        "sys.exit(127)",  # looks like a missing binary
        "sys.stderr.write(' not logged in');sys.exit(1)",
    ],
)
async def test_claude_detail_never_carries_cli_output(tmp_path, tail):
    cfg = make_config(tmp_path, script(tmp_path / "claude", LEAKY + tail))
    r = await AccountProber(cfg).probe(acct(cfg, "claude-a"))
    assert r.status in ("error", "auth")
    assert not [s for s in SECRETS if s[:12] in r.detail], r.detail
    assert "sk-ant" not in r.detail and "eyJ" not in r.detail


async def test_codex_detail_never_carries_app_server_output(tmp_path):
    crash = script(tmp_path / "codex", LEAKY + "sys.exit(3)")
    cfg = make_config(tmp_path)
    p = AccountProber(cfg, timeout=3, codex_command=[str(crash)])
    r = await p.probe(acct(cfg, "codex-a"))
    assert r.status == "error"
    assert "sk-ant" not in r.detail and "eyJ" not in r.detail


async def test_codex_detail_never_carries_an_rpc_error_message(tmp_path):
    p, cfg, _ = codex_prober(tmp_path, {"account_error": " ".join(SECRETS)})
    r = await p.probe(acct(cfg, "codex-a"))
    assert (r.status, r.detail) == ("error", "codex app-server error -32000")


def test_claude_prefix(tmp_path):
    assert AccountProber(make_config(tmp_path)).claude_prefix() == ["claude"]
    cli = tmp_path / "bin" / "claude"
    assert AccountProber(make_config(tmp_path, cli)).claude_prefix() == [str(cli)]
    srv = make_config(tmp_path, cli, **server(tmp_path, tmp_path / "w"))
    assert AccountProber(srv).claude_prefix() == [str(tmp_path / "w")]


def test_probe_timeout_setting_bounds(tmp_path):
    assert make_config(tmp_path).settings.probe_timeout_seconds == 20.0
    for bad in (0, -1, 121):
        with pytest.raises(ValueError):
            make_config(tmp_path, probe_timeout_seconds=bad)
    assert AccountProber(make_config(tmp_path, probe_timeout_seconds=3)).timeout == 3


# --- Codex ------------------------------------------------------------------


def codex_prober(tmp_path, script_data, timeout=5.0):
    fake = FakeCodex(tmp_path, script_data)
    cfg = make_config(tmp_path)
    prober = AccountProber(
        cfg,
        timeout=timeout,
        codex_command=fake.command,
        codex_env_for=lambda d: {**fake.env, "CODEX_HOME": str(d)},
    )
    return prober, cfg, fake


async def test_codex_ok_with_weekly_and_session_windows(tmp_path):
    p, cfg, fake = codex_prober(
        tmp_path,
        {
            "account": {
                "account": {"type": "chatgpt", "email": "a@b.c", "planType": "pro"},
                "requiresOpenaiAuth": False,
            },
            "rate_limits": {
                "accountId": "acc-1",
                "rateLimits": {
                    "primary": {
                        "usedPercent": 40,
                        "windowDurationMins": 300,
                        "resetsAt": 1790000000,
                    },
                    "secondary": {
                        "usedPercent": 91,
                        "windowDurationMins": 10080,
                        "resetsAt": 1790500000,
                    },
                },
            },
        },
    )
    r = await p.probe(acct(cfg, "codex-a"))
    assert (r.status, r.plan, r.fingerprint) == ("ok", "pro", fingerprint_of("acc-1"))
    assert [(w.kind, w.used_percent) for w in r.windows] == [
        ("session", 40),
        ("weekly", 91),
    ]
    assert r.windows[1].resets_at.timestamp() == 1790500000 and not r.limit_reached
    assert fake.received("account/read") == [{"refreshToken": False}]


async def test_codex_fingerprint_falls_back_to_email(tmp_path):
    p, cfg, _ = codex_prober(tmp_path, {})
    r = await p.probe(acct(cfg, "codex-a"))
    assert (r.status, r.fingerprint) == ("ok", fingerprint_of("fake@example.com"))


async def test_codex_api_key_account_has_no_fingerprint(tmp_path):
    p, cfg, _ = codex_prober(
        tmp_path,
        {"account": {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True}},
    )
    r = await p.probe(acct(cfg, "codex-a"))
    assert (r.status, r.plan, r.fingerprint) == ("ok", "apiKey", None)


async def test_codex_not_logged_in_is_auth(tmp_path):
    p, cfg, _ = codex_prober(
        tmp_path, {"account": {"account": None, "requiresOpenaiAuth": True}}
    )
    assert (await p.probe(acct(cfg, "codex-a"))).status == "auth"


async def test_codex_without_login_but_none_required_is_not_auth(tmp_path):
    p, cfg, _ = codex_prober(
        tmp_path, {"account": {"account": None, "requiresOpenaiAuth": False}}
    )
    assert (await p.probe(acct(cfg, "codex-a"))).status == "ok"


async def test_codex_malformed_account_is_error(tmp_path):
    p, cfg, _ = codex_prober(tmp_path, {"account": {"account": "chatgpt"}})
    assert (await p.probe(acct(cfg, "codex-a"))).status == "error"


async def test_codex_limit_reached_flag(tmp_path):
    p, cfg, _ = codex_prober(
        tmp_path,
        {
            "rate_limits": {
                "rateLimits": {
                    "primary": {
                        "usedPercent": 100,
                        "windowDurationMins": 300,
                        "resetsAt": 1790000000,
                    },
                    "rateLimitReachedType": "rate_limit_reached",
                }
            }
        },
    )
    assert (await p.probe(acct(cfg, "codex-a"))).limit_reached is True


async def test_codex_odd_window_values_do_not_crash(tmp_path):
    p, cfg, _ = codex_prober(
        tmp_path,
        {
            "rate_limits": {
                "rateLimits": {
                    "primary": {"usedPercent": "lots", "windowDurationMins": 300},
                    "secondary": {
                        "usedPercent": 10,
                        "windowDurationMins": "week",
                        "resetsAt": 10**18,
                    },
                    "credits": {"usedPercent": 5, "resetsAt": True},
                }
            }
        },
    )
    r = await p.probe(acct(cfg, "codex-a"))
    assert r.status == "ok"
    assert [(w.kind, w.used_percent, w.resets_at) for w in r.windows] == [
        ("other", 10, None)
    ]


async def test_codex_rate_limits_error_keeps_ok(tmp_path):
    p, cfg, _ = codex_prober(
        tmp_path, {"rate_limits_error": "not available for api key"}
    )
    r = await p.probe(acct(cfg, "codex-a"))
    assert (r.status, r.windows) == ("ok", ())


async def test_codex_hang_is_bounded(tmp_path):
    p, cfg, _ = codex_prober(tmp_path, {"account_hang": True}, timeout=0.7)
    start = time.monotonic()
    r = await p.probe(acct(cfg, "codex-a"))
    assert r.status == "error" and "timed out" in r.detail
    assert time.monotonic() - start < 6


async def test_codex_that_cannot_start_is_error(tmp_path):
    cfg = make_config(tmp_path)
    p = AccountProber(cfg, timeout=2, codex_command=[str(tmp_path / "no-such-codex")])
    r = await p.probe(acct(cfg, "codex-a"))
    assert r.status == "error"


async def test_codex_default_command_and_env(tmp_path, monkeypatch):
    seen = {}

    class Conn:
        def __init__(self, command, env, cwd, **kw):
            seen.update(command=list(command), env=dict(env), cwd=cwd)

        async def start(self):
            raise __import__(
                "switchboard.runtimes.codex_rpc", fromlist=["x"]
            ).CodexUnavailable("nope")

        async def close(self, grace=0):
            pass

    monkeypatch.setattr("switchboard.core.account_health.CodexConnection", Conn)
    cfg = make_config(tmp_path, codex_cli=tmp_path / "codex")
    r = await AccountProber(cfg).probe(acct(cfg, "codex-a"))
    assert r.status == "error"
    assert seen["command"] == [
        str(tmp_path / "codex"),
        "app-server",
        "--listen",
        "stdio://",
    ]
    assert seen["env"]["CODEX_HOME"] == str(tmp_path / "xa")


async def test_fake_app_server_finds_its_script_in_codex_home(tmp_path):
    home = tmp_path / "xa"
    home.mkdir()
    (home / "fake_script.json").write_text(
        json.dumps({"rate_limits": {"accountId": "acc-home", "rateLimits": {}}})
    )
    cfg = make_config(tmp_path)
    p = AccountProber(
        cfg,
        timeout=5,
        codex_command=FakeCodex(tmp_path).command,
        codex_env_for=lambda d: {"PATH": os.environ["PATH"], "CODEX_HOME": str(d)},
    )
    r = await p.probe(acct(cfg, "codex-a"))
    assert (r.status, r.fingerprint) == ("ok", fingerprint_of("acc-home"))
    assert '"account/read"' in (home / "fake.log").read_text()


# --- Shared -----------------------------------------------------------------


def test_window_kind():
    assert [window_kind(m) for m in (300, 10080, 43200, None)] == [
        "session",
        "weekly",
        "other",
        "other",
    ]


def test_fingerprint_of_is_16_hex_and_ignores_whitespace():
    assert len(fingerprint_of("x")) == 16 and fingerprint_of("x\n") == fingerprint_of(
        "x"
    )
    assert fingerprint_of("a") != fingerprint_of("b")


async def test_concurrent_probes_one_hanging_does_not_delay_the_other(tmp_path):
    hung = make_config(
        tmp_path, script(tmp_path / "claude", "import time;time.sleep(30)")
    )
    p_hung = AccountProber(hung, timeout=3)
    p_codex, cfg, _ = codex_prober(tmp_path, {}, timeout=3)
    start = time.monotonic()
    fast_done = []

    async def fast():
        r = await p_codex.probe(acct(cfg, "codex-a"))
        fast_done.append(time.monotonic() - start)
        return r

    slow, quick = await asyncio.gather(p_hung.probe(acct(hung, "claude-a")), fast())
    assert slow.status == "error" and quick.status == "ok"
    assert fast_done[0] < 2.5


async def test_run_cmd_kills_the_process_group(tmp_path):
    pidfile = tmp_path / "pid"
    s = script(
        tmp_path / "x",
        "import os,subprocess,time\n"
        "child = subprocess.Popen(['sleep', '30'])\n"
        f"open({str(pidfile)!r},'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
        "time.sleep(30)",
    )
    res = await run_cmd([str(s)], {"PATH": os.environ["PATH"]}, 0.5)
    assert res.timed_out and res.code == 124
    for pid in map(int, pidfile.read_text().split()):
        assert await wait_gone(pid), pid


async def test_run_cmd_kills_the_group_when_cancelled(tmp_path):
    pidfile = tmp_path / "pid"
    s = script(
        tmp_path / "x",
        f"import os,time;open({str(pidfile)!r},'w').write(str(os.getpid()))\n"
        "time.sleep(30)",
    )
    task = asyncio.create_task(run_cmd([str(s)], {}, 30))
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await wait_gone(int(pidfile.read_text()))


async def test_run_cmd_grandchild_holding_stdout_is_bounded(tmp_path):
    # The command exits at once but leaves a child that keeps stdout open.
    s = script(
        tmp_path / "x",
        "import subprocess;subprocess.Popen(['sleep', '30']);print('{}')",
    )
    start = time.monotonic()
    res = await run_cmd([str(s)], {"PATH": os.environ["PATH"]}, 0.5)
    assert res.timed_out and time.monotonic() - start < 5


async def test_run_cmd_missing_binary_and_output_caps(tmp_path):
    missing = await run_cmd([str(tmp_path / "nope")], {}, 1)
    assert missing.code == 127 and not missing.timed_out
    big = script(
        tmp_path / "big",
        "import sys;sys.stdout.write('x'*50000);sys.stderr.write('y'*5000)",
    )
    res = await run_cmd([str(big)], {}, 5)
    assert (res.code, len(res.out), len(res.err)) == (0, 20000, 2000)
