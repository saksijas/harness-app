"""`switchboard account login|list|check|disable|enable` (M3c Task 6).

Driven through `cli.main` against a real Core, the real AccountProber and
HealthMonitor; fakes only at the external boundary (fake `claude` and
`codex` executables).

Failure modes pinned here (written before the code):
1. the same Anthropic account logged into two aliases ends `duplicate`
   (exit 1, a `fix:` naming the first alias), never two healthy aliases;
2. a provider login that exits non-zero or is aborted is not verified and
   not recorded as a success;
3. `account login` with stdin not a terminal exits 2 and runs nothing;
4. re-logging an alias into a different account is drift with the
   `--accept-login` fix, not silently adopted; `--accept-login` without an
   alias or without a pending change exits 2 and changes nothing;
5. `list` shows a saved verdict as current (Fix accounts-live: it probes
   every account now; test_account_live has the rest), and it never prints a
   path, a token or a fingerprint beyond 8 characters;
6. `enable` on an unknown alias still prints `unknown account: X`, exit 2;
7. `disable` sets the operator flag, which a good probe never clears, and
   `enable` clears it;
8. a verified login on an account a run switched off makes it usable again
   (the operator just verified it), but never clears `disabled`;
9. the login runs with an allowlisted environment: no SWITCHBOARD_* and no
   GH_* reach the provider CLI; Codex gets `login` with CODEX_HOME;
10. server mode: a missing account directory is never created (it belongs
    to the worker user): the `install -d` command for the right owner is
    printed and nothing runs; the login goes through the sudo wrappers.
(`codex-worker login --with-api-key` and `exec` stay refused: test_deploy.)
"""

import json
import stat
import sys

import pytest
import yaml

from switchboard import account_cli
from switchboard.account_cli import run  # noqa: F401  (imported to fail early)
from switchboard.cli import main
from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.service import Core
from switchboard.core.store import connect

FAKE_CLAUDE = """#!{py}
import json, os, sys
d = os.environ["CLAUDE_CONFIG_DIR"]
args = sys.argv[1:]
f = os.path.join(d, ".claude.json")
with open(os.path.join(d, "calls.log"), "a") as log:
    log.write(json.dumps({{"args": args, "env": sorted(os.environ)}}) + "\\n")
if args[:2] == ["auth", "login"]:
    os.makedirs(d, exist_ok=True)
    uuid = open(os.path.join(d, "next_uuid")).read().strip()
    json.dump({{"oauthAccount": {{"accountUuid": uuid}}}}, open(f, "w"))
elif args[:2] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": os.path.exists(f), "subscriptionType": "max"}}))
elif args[:1] == ["-p"]:  # 084: the real request of check and login
    ok = os.path.exists(f)
    print(json.dumps({{"is_error": not ok, "result": "OK" if ok else "Not logged in"}}))
    sys.exit(0 if ok else 1)
"""

FAKE_CODEX = """#!{py}
import json, os, sys
home = os.environ["CODEX_HOME"]
args = sys.argv[1:]
with open(os.path.join(home, "calls.log"), "a") as log:
    log.write(json.dumps({{"args": args, "env": sorted(os.environ)}}) + "\\n")
if args == ["login"]:
    email = open(os.path.join(home, "next_email")).read().strip()
    acct = {{"type": "chatgpt", "email": email, "planType": "pro"}}
    with open(os.path.join(home, "fake_script.json"), "w") as fh:
        json.dump({{"account": {{"account": acct}}}}, fh)
elif args[:1] == ["app-server"]:
    os.execv(sys.executable, [sys.executable, {server!r}])
else:
    sys.exit(2)
"""


def _exe(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def setup(tmp_path, *, codex=False, extra=None, without_dirs=frozenset()):
    from tests.fakes.fake_codex import SERVER

    cli = _exe(tmp_path / "claude", FAKE_CLAUDE.format(py=sys.executable))
    codex_cli = _exe(
        tmp_path / "codex", FAKE_CODEX.format(py=sys.executable, server=str(SERVER))
    )
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    settings = {
        "db_path": str(tmp_path / "sb.db"),
        "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com",
        "claude_cli": str(cli),
        "codex_cli": str(codex_cli),
        "probe_timeout_seconds": 10,
        **(extra or {}),
    }
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(settings))
    aliases = ["claude-a", "claude-b"] + (["codex-a"] if codex else [])
    accounts = [
        {"alias": a, "provider": a.split("-")[0], "config_dir": str(tmp_path / a)}
        for a in aliases
    ]
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": accounts}))
    (cfg / "repos.yaml").write_text(yaml.safe_dump({"repos": []}))
    for a in aliases:
        if a not in without_dirs:
            (tmp_path / a).mkdir()
    if codex and "codex-a" not in without_dirs:
        # not logged in until `codex login` writes the script
        (tmp_path / "codex-a" / "fake_script.json").write_text(
            json.dumps({"account": {"account": None, "requiresOpenaiAuth": True}})
        )
    return cfg


def login(tmp_path, cfg, alias, uuid, monkeypatch, tty=True):
    (tmp_path / alias / "next_uuid").write_text(uuid)
    monkeypatch.setattr("sys.stdin.isatty", lambda: tty, raising=False)
    return main(["account", "login", alias, "--config", str(cfg)])


def db(tmp_path):
    return Core(connect(tmp_path / "sb.db"))


def calls(tmp_path, alias):
    path = tmp_path / alias / "calls.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_login_verifies_and_records_the_fingerprint(tmp_path, monkeypatch, capsys):
    cfg = setup(tmp_path)
    assert login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch) == 0
    s = st.get_state(db(tmp_path), "claude-a")
    assert (s.health, len(s.fingerprint)) == ("ok", 16)
    out = capsys.readouterr().out
    assert "claude-a: ok" in out
    assert "uuid-1" not in out and s.fingerprint not in out
    assert [c["args"] for c in calls(tmp_path, "claude-a")][:2] == [
        ["auth", "login"], ["auth", "status", "--json"]]  # fmt: skip


def test_same_account_under_two_aliases_is_refused(tmp_path, monkeypatch, capsys):
    cfg = setup(tmp_path)
    assert login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch) == 0
    assert login(tmp_path, cfg, "claude-b", "uuid-1", monkeypatch) == 1
    out = capsys.readouterr().out
    # M3c Task 6 fixes: only the status label before the fix line (the
    # monitor's detail, "same login as claude-a; fix: ...", carried a second
    # fix command); the detail stays in the row.
    assert "claude-b: duplicate login\n  fix: switchboard account login" in out
    assert out.count("fix:") == 1
    s = st.get_state(db(tmp_path), "claude-b")
    assert "same login as claude-a" in s.health_detail
    assert st.get_state(db(tmp_path), "claude-b").health == "duplicate"
    assert capacity.pick_account(db(tmp_path), "claude", ["claude-b"]) == "claude-a"


def test_relogin_into_another_account_is_drift_until_accepted(
    tmp_path, monkeypatch, capsys
):
    cfg = setup(tmp_path)
    login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch)
    first = st.get_state(db(tmp_path), "claude-a").fingerprint
    assert login(tmp_path, cfg, "claude-a", "uuid-2", monkeypatch) == 1
    assert "--accept-login" in capsys.readouterr().out
    s = st.get_state(db(tmp_path), "claude-a")
    assert (s.health, s.fingerprint) == ("drift", first)  # baseline kept
    assert capacity.pick_account(db(tmp_path), "claude", ["claude-a"]) != "claude-a"
    assert (
        main(["account", "check", "claude-a", "--accept-login", "--config", str(cfg)])
        == 0
    )
    s = st.get_state(db(tmp_path), "claude-a")
    assert (s.health, s.drift_fingerprint) == ("ok", None)
    assert s.fingerprint != first


def test_accept_login_needs_an_alias_and_a_pending_change(
    tmp_path, monkeypatch, capsys
):
    cfg = setup(tmp_path)
    login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch)
    capsys.readouterr()
    before = st.get_state(db(tmp_path), "claude-a")
    assert main(["account", "check", "--accept-login", "--config", str(cfg)]) == 2
    assert "needs an alias" in capsys.readouterr().err
    assert (
        main(["account", "check", "claude-a", "--accept-login", "--config", str(cfg)])
        == 2
    )
    assert "no login change" in capsys.readouterr().err
    assert st.get_state(db(tmp_path), "claude-a") == before


def test_login_without_a_terminal_runs_nothing(tmp_path, monkeypatch, capsys):
    cfg = setup(tmp_path)
    assert login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch, tty=False) == 2
    assert not (tmp_path / "claude-a" / ".claude.json").exists()
    assert calls(tmp_path, "claude-a") == []
    assert "terminal" in capsys.readouterr().err


def test_failed_provider_login_is_not_verified(tmp_path, monkeypatch, capsys):
    cfg = setup(tmp_path)
    # no next_uuid file: the fake CLI crashes, exit != 0
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    assert main(["account", "login", "claude-a", "--config", str(cfg)]) == 1
    assert st.get_state(db(tmp_path), "claude-a").health == "unknown"
    assert [c["args"] for c in calls(tmp_path, "claude-a")] == [["auth", "login"]]
    assert "nothing was verified" in capsys.readouterr().err


def test_login_env_is_an_allowlist(tmp_path, monkeypatch):
    cfg = setup(tmp_path)
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "secret")
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    assert login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch) == 0
    for call in calls(tmp_path, "claude-a"):
        assert "CLAUDE_CONFIG_DIR" in call["env"]
        leaked = [
            n
            for n in call["env"]
            if n.startswith(("SWITCHBOARD_", "GH_", "GITHUB_", "ANTHROPIC_"))
        ]
        assert leaked == []


def test_list_probes_now_and_shows_fix_lines(tmp_path, capsys):
    cfg = setup(tmp_path)
    assert (
        main(
            [
                "account",
                "disable",
                "claude-b",
                "--reason",
                "billing",
                "--config",
                str(cfg),
            ]
        )
        == 0
    )
    assert main(["account", "list", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    # Fix accounts-live: claude-a was never logged in; the probe says so now
    # (it read "ready" from the saved, never-probed row before).
    assert "claude-a" in out and "needs login" in out and "ready" not in out
    assert f"fix: switchboard account login claude-a --config {cfg}" in out
    assert (
        "disabled" in out
        and f"fix: switchboard account enable claude-b --config {cfg}" in out
    )
    assert str(tmp_path / "claude-a") not in out  # no account directories
    probe = ["auth", "status", "--json"]
    assert [c["args"] for c in calls(tmp_path, "claude-a")] == [probe]
    assert [c["args"] for c in calls(tmp_path, "claude-b")] == [probe]


def test_list_json_has_no_paths_and_short_fingerprints(tmp_path, monkeypatch, capsys):
    cfg = setup(tmp_path)
    login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch)
    capsys.readouterr()
    main(["account", "list", "--json", "--config", str(cfg)])
    data = json.loads(capsys.readouterr().out)
    assert {a["alias"] for a in data} == {"claude-a", "claude-b"}
    text = json.dumps(data)
    assert "config_dir" not in text and str(tmp_path / "claude-a") not in text
    a = next(r for r in data if r["alias"] == "claude-a")
    full = st.get_state(db(tmp_path), "claude-a").fingerprint
    assert a["fingerprint"] == full[:8] and full not in text


def test_check_reports_each_account_and_exit_code(tmp_path, monkeypatch, capsys):
    cfg = setup(tmp_path)
    login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch)
    capsys.readouterr()
    assert (
        main(["account", "check", "--config", str(cfg)]) == 1
    )  # claude-b has no login
    out = capsys.readouterr().out
    assert "claude-a: ok" in out and "claude-b: needs login" in out
    assert "fix: switchboard account login claude-b" in out
    assert main(["account", "check", "claude-a", "--config", str(cfg)]) == 0


def test_disable_survives_a_good_probe_and_enable_clears_it(
    tmp_path, monkeypatch, capsys
):
    cfg = setup(tmp_path)
    login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch)
    assert main(["account", "disable", "claude-a", "--config", str(cfg)]) == 0
    assert main(["account", "check", "claude-a", "--config", str(cfg)]) == 1
    assert "claude-a: disabled" in capsys.readouterr().out
    core = db(tmp_path)
    assert st.get_state(core, "claude-a").disabled
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"
    assert main(["account", "enable", "claude-a", "--config", str(cfg)]) == 0
    assert "enabled claude-a" in capsys.readouterr().out
    assert not st.get_state(core, "claude-a").disabled
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-a"


def test_verified_login_brings_back_a_switched_off_account_but_not_a_disabled_one(
    tmp_path, monkeypatch, capsys
):
    cfg = setup(tmp_path)
    core = db(tmp_path)
    main(["account", "list", "--config", str(cfg)])  # syncs the rows
    capacity.mark_unusable(core, "claude-a")  # a run failed with `auth`
    assert login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch) == 0
    assert st.get_state(core, "claude-a").usable
    capacity.mark_unusable(core, "claude-a")
    st.set_disabled(core, "claude-a", True, "billing")
    assert login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch) == 1
    s = st.get_state(core, "claude-a")
    assert s.disabled and not s.usable
    assert "fix: switchboard account enable claude-a" in capsys.readouterr().out


def test_enable_unknown_alias_is_unchanged(tmp_path, capsys):
    cfg = setup(tmp_path)
    assert main(["account", "enable", "nope", "--config", str(cfg)]) == 2
    assert "unknown account: nope" in capsys.readouterr().err
    for cmd in (["login", "nope"], ["disable", "nope"], ["check", "nope"]):
        assert main(["account", *cmd, "--config", str(cfg)]) == 2
        assert "unknown account: nope" in capsys.readouterr().err


def test_codex_login_runs_pinned_login_with_codex_home(tmp_path, monkeypatch, capsys):
    cfg = setup(tmp_path, codex=True)
    monkeypatch.setenv("GH_TOKEN", "secret")
    assert main(["account", "check", "codex-a", "--config", str(cfg)]) == 1
    assert "codex-a: needs login" in capsys.readouterr().out
    (tmp_path / "codex-a" / "next_email").write_text("me@example.com")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    assert main(["account", "login", "codex-a", "--config", str(cfg)]) == 0
    assert "codex-a: ok" in capsys.readouterr().out
    log = calls(tmp_path, "codex-a")
    assert ["login"] in [c["args"] for c in log]  # laptop mode: bare `login`
    assert not [c for c in log if "--device-auth" in c["args"]]
    for call in log:
        assert "CODEX_HOME" in call["env"] and "GH_TOKEN" not in call["env"]
    s = st.get_state(db(tmp_path), "codex-a")
    assert (s.health, s.usable, len(s.fingerprint)) == ("ok", True, 16)


def server_config(tmp_path, *, missing=False):
    libexec = "/usr/local/libexec/switchboard"
    extra = {
        "worker_user": "sbworker",
        "worker_cli": f"{libexec}/worker-cli",
        "codex_worker_user": "sbcodex",
        "codex_worker_cli": f"{libexec}/codex-worker-cli",
    }
    without = {"claude-a", "codex-a"} if missing else set()
    return setup(tmp_path, codex=True, extra=extra, without_dirs=without)


def test_server_mode_never_creates_the_account_dir(tmp_path, monkeypatch, capsys):
    cfg = server_config(tmp_path, missing=True)
    ran = []
    monkeypatch.setattr(
        account_cli, "_interactive", lambda argv, env: ran.append(argv) or 0
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    assert main(["account", "login", "claude-a", "--config", str(cfg)]) == 2
    err = capsys.readouterr().err
    assert f"install -d -o sbworker -m 0700 {tmp_path / 'claude-a'}" in err
    assert main(["account", "login", "codex-a", "--config", str(cfg)]) == 2
    err = capsys.readouterr().err
    assert f"install -d -o sbcodex -m 0700 {tmp_path / 'codex-a'}" in err
    assert ran == [] and not (tmp_path / "claude-a").exists()


def test_server_mode_dir_the_daemon_cannot_see_is_not_missing(
    tmp_path, monkeypatch, capsys
):
    """The daemon user may not search the worker user's accounts root: that is
    not "missing" (no install -d hint); the login runs and the wrapper, as
    the owner, validates the directory."""
    cfg = server_config(tmp_path)
    hidden = tmp_path / "hidden"
    (hidden / "claude-a").mkdir(parents=True)
    accounts = [{"alias": "claude-a", "provider": "claude",
                 "config_dir": str(hidden / "claude-a")}]  # fmt: skip
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": accounts}))
    ran = []
    monkeypatch.setattr(account_cli, "_interactive", lambda a, e: ran.append(a) or 3)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    hidden.chmod(0)
    try:
        code = main(["account", "login", "claude-a", "--config", str(cfg)])
    finally:
        hidden.chmod(0o700)
    assert code == 1 and len(ran) == 1
    assert "install -d" not in capsys.readouterr().err


def test_server_mode_logs_in_through_the_sudo_wrappers(tmp_path, monkeypatch):
    cfg = server_config(tmp_path)
    ran = []
    monkeypatch.setattr(
        account_cli, "_interactive", lambda argv, env: ran.append((argv, env)) or 7
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setenv("TMPDIR", "/tmp/somewhere")
    assert main(["account", "login", "claude-a", "--config", str(cfg)]) == 1
    assert main(["account", "login", "codex-a", "--config", str(cfg)]) == 1
    (claude_argv, claude_env), (codex_argv, codex_env) = ran
    assert claude_argv == ["/usr/local/libexec/switchboard/worker-cli", "auth", "login"]
    assert claude_env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude-a")
    # M3c Task 6 fixes: server mode logs Codex in with device auth (a headless
    # host cannot take the browser callback); codex-worker pins this vector.
    assert codex_argv == [
        "/usr/local/libexec/switchboard/codex-worker-cli",
        "login",
        "--device-auth",
    ]
    assert codex_env["CODEX_HOME"] == str(tmp_path / "codex-a")
    # codex-worker only accepts a run's own temp dir as TMPDIR.
    assert "TMPDIR" not in codex_env


# M3c Task 6 fixes. Failure modes pinned here (written before the code):
# 11. a fix line printed by the monitor or the CLI cannot be run as written:
#     no `--config` (and `--config` has no default), or an unquoted path;
# 12. `account check` prints two fix commands for one account (the monitor's
#     detail and the status's own fix line);
# 13. `enable` makes a logged-out, duplicate or drifted login usable, or
#     silently clears a cooldown (a weekly limit hits again at once);
# 14. `--accept-login` half-applies (baseline moved, health still `drift`)
#     when its second write fails; a `drift` with no pending login offers
#     `--accept-login`, which can only fail;
# 15. a missing account dir with a space or `;` gives an `install -d` hint
#     that runs something else;
# 16. a cooling account whose login is fine fails `account check` (exit 1).


def test_config_defaults_to_the_env_then_etc(tmp_path, monkeypatch, capsys):
    from switchboard import config as config_module

    cfg = setup(tmp_path)
    monkeypatch.setattr(config_module, "DEFAULT_CONFIG_DIR", tmp_path / "no-etc")
    monkeypatch.delenv("SWITCHBOARD_CONFIG", raising=False)
    # Neither set: still required, as before.
    with pytest.raises(SystemExit) as exc:
        main(["account", "list"])
    assert exc.value.code == 2
    assert "--config" in capsys.readouterr().err
    # SWITCHBOARD_CONFIG, for every subcommand that takes --config.
    monkeypatch.setenv("SWITCHBOARD_CONFIG", str(cfg))
    assert main(["account", "disable", "claude-b"]) == 0
    assert main(["account", "list"]) == 0
    assert f"fix: switchboard account enable claude-b --config {cfg}" in (
        capsys.readouterr().out
    )
    assert main(["persona", "list"]) == 0
    assert main(["repo", "list"]) == 0
    assert main(["codex-trust"]) == 0
    # /etc/switchboard when it exists and the env is not set.
    monkeypatch.delenv("SWITCHBOARD_CONFIG")
    monkeypatch.setattr(config_module, "DEFAULT_CONFIG_DIR", cfg)
    capsys.readouterr()
    assert main(["account", "list"]) == 0
    assert f"--config {cfg}" in capsys.readouterr().out
    # An explicit --config still wins over both.
    other = tmp_path / "other"
    other.mkdir()
    o = setup(other)
    monkeypatch.setenv("SWITCHBOARD_CONFIG", str(cfg))
    assert main(["account", "disable", "claude-a", "--config", str(o)]) == 0
    assert main(["account", "list", "--config", str(o)]) == 0
    assert f"--config {o}" in capsys.readouterr().out


def test_monitor_fix_lines_carry_the_config_dir(tmp_path):
    import asyncio

    from switchboard.app import build
    from switchboard.config import load_config
    from switchboard.core.account_state import ProbeResult
    from switchboard.runtimes.fake import FakeRuntime
    from tests.test_health_monitor import FakeProber, ok

    cfg = setup(tmp_path)
    prober = FakeProber(
        {"claude-a": ProbeResult("auth", "not logged in"), "claude-b": ok("b" * 16)}
    )
    app, manager = build(
        load_config(cfg), runtimes={"claude": FakeRuntime()}, prober=prober
    )
    asyncio.run(app.state.health.check())
    notes = [
        r[0]
        for r in manager.core.conn.execute(
            "SELECT text FROM messages WHERE direction = 'orch_to_user'"
        )
    ]
    assert any(
        n.endswith(f"fix: switchboard account login claude-a --config {cfg}")
        for n in notes
    ), notes
    # duplicate and drift details name the config dir too
    prober.results["claude-a"] = ok("b" * 16)
    asyncio.run(app.state.health.check())
    detail = st.get_state(manager.core, "claude-a").health_detail
    assert f"switchboard account login claude-a --config {cfg} with" in detail
    prober.results["claude-a"] = ok("a" * 16)
    prober.results["claude-b"] = ok("c" * 16)
    asyncio.run(app.state.health.check())
    detail = st.get_state(manager.core, "claude-b").health_detail
    # (the long test path runs past the stored detail's 300 characters, so
    # only the first command is checked whole)
    assert f"account check claude-b --accept-login --config {cfg}," in detail
    manager.core.conn.close()


def test_check_prints_one_fix_command_per_account(tmp_path, monkeypatch, capsys):
    cfg = setup(tmp_path)
    login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch)
    # The duplicate's detail carries the monitor's own fix; check prints only
    # the status label before its fix line.
    assert login(tmp_path, cfg, "claude-b", "uuid-1", monkeypatch) == 1
    capsys.readouterr()
    assert main(["account", "check", "--config", str(cfg)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert "claude-b: duplicate login" in lines
    b = lines[lines.index("claude-b: duplicate login") :]
    assert b[1] == f"  fix: switchboard account login claude-b --config {cfg}"
    assert sum("switchboard account" in line for line in lines) == 1
    assert lines[0] == "claude-a: ok - logged in"


def logged_in(tmp_path, monkeypatch, capsys):
    cfg = setup(tmp_path)
    login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch)
    login(tmp_path, cfg, "claude-b", "uuid-2", monkeypatch)
    capsys.readouterr()
    return cfg, db(tmp_path)


def enable(cfg, *extra):
    return main(["account", "enable", "claude-a", *extra, "--config", str(cfg)])


def test_enable_refuses_a_logged_out_account(tmp_path, monkeypatch, capsys):
    cfg, core = logged_in(tmp_path, monkeypatch, capsys)
    (tmp_path / "claude-a" / ".claude.json").unlink()  # logged out
    assert main(["account", "check", "claude-a", "--config", str(cfg)]) == 1
    st.set_disabled(core, "claude-a", True, "billing")
    capsys.readouterr()
    assert enable(cfg) == 1
    out = capsys.readouterr().out
    assert "claude-a: needs login" in out
    assert f"fix: switchboard account login claude-a --config {cfg}" in out
    s = st.get_state(core, "claude-a")
    # the operator flag is what `disable` set: cleared; the login is not
    assert (s.disabled, s.usable, s.health) == (False, False, "auth")
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"


def test_enable_refuses_a_duplicate_or_drifted_login(tmp_path, monkeypatch, capsys):
    cfg, core = logged_in(tmp_path, monkeypatch, capsys)
    st.record_health(core, "claude-a", "duplicate", "same login as claude-b")
    assert enable(cfg) == 1
    out = capsys.readouterr().out
    assert "claude-a: duplicate login" in out and "account login claude-a" in out
    st.set_fingerprint(core, "claude-a", "d" * 16, drift=True)
    st.record_health(core, "claude-a", "drift", "the login changed")
    assert enable(cfg) == 1
    out = capsys.readouterr().out
    assert "claude-a: login changed" in out and "--accept-login" in out
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"
    # a run's switch-off on a flagged login stays off
    capacity.mark_unusable(core, "claude-a")
    for health in ("duplicate", "drift"):
        st.record_health(core, "claude-a", health, "flagged")
        assert enable(cfg) == 1
        assert "fix: switchboard account login claude-a" in capsys.readouterr().out
        s = st.get_state(core, "claude-a")
        assert (s.usable, s.health) == (False, health)
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"


def test_enable_brings_back_a_run_switch_off(tmp_path, monkeypatch, capsys):
    cfg, core = logged_in(tmp_path, monkeypatch, capsys)
    capacity.mark_unusable(core, "claude-a")  # a run failed with `auth`
    assert enable(cfg) == 0
    assert "enabled claude-a" in capsys.readouterr().out
    assert st.get_state(core, "claude-a").usable
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-a"


def test_enable_keeps_a_cooldown_unless_cleared(tmp_path, monkeypatch, capsys):
    from datetime import timedelta

    cfg, core = logged_in(tmp_path, monkeypatch, capsys)
    until = core.clock() + timedelta(days=3)
    st.set_typed_cooldown(core, "claude-a", until, "weekly", "weekly limit")
    st.set_disabled(core, "claude-a", True)
    assert enable(cfg) == 0
    out = capsys.readouterr().out
    assert "enabled claude-a" in out and "cooling (weekly)" in out
    override = f"switchboard account enable claude-a --clear-cooldown --config {cfg}"
    assert f"override: {override}" in out and "weekly limit" in out
    s = st.get_state(core, "claude-a")
    assert not s.disabled and s.cooldown_until is not None
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"
    # list shows the same override, never as a plain fix
    main(["account", "list", "--config", str(cfg)])
    out = capsys.readouterr().out
    assert f"override: {override}" in out
    assert "fix: switchboard account enable" not in out
    assert enable(cfg, "--clear-cooldown") == 0
    out = capsys.readouterr().out
    assert "cooldown cleared" in out and "weekly limit" in out
    s = st.get_state(core, "claude-a")
    assert (s.cooldown_until, s.cooldown_kind) == (None, None)
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-a"


def test_accept_login_is_one_transaction(tmp_path, monkeypatch, capsys):
    cfg, core = logged_in(tmp_path, monkeypatch, capsys)
    first = st.get_state(core, "claude-a").fingerprint
    assert login(tmp_path, cfg, "claude-a", "uuid-3", monkeypatch) == 1
    before = st.get_state(core, "claude-a")
    assert (before.health, before.fingerprint) == ("drift", first)
    seen = []
    real_event = Core._event

    def failing_event(self, *a, **kw):
        seen.append(a)
        if len(seen) == 2:
            raise RuntimeError("disk full")
        return real_event(self, *a, **kw)

    monkeypatch.setattr(Core, "_event", failing_event)
    with pytest.raises(RuntimeError):
        st.accept_drift(core, "claude-a")
    assert st.get_state(core, "claude-a") == before  # nothing half-applied
    monkeypatch.setattr(Core, "_event", real_event)
    st.accept_drift(core, "claude-a")
    s = st.get_state(core, "claude-a")
    assert (s.health, s.fingerprint, s.drift_fingerprint) == (
        "unknown",
        before.drift_fingerprint,
        None,
    )


def test_drift_without_a_pending_login_says_run_check(tmp_path, monkeypatch, capsys):
    cfg, core = logged_in(tmp_path, monkeypatch, capsys)
    st.record_health(core, "claude-a", "drift", "the login changed")
    # Fix accounts-live: `list` probes now; a probe that cannot run keeps the
    # saved (flagged) verdict, which is what this test reads.
    cli = tmp_path / "claude"
    cli.chmod(0o644)
    main(["account", "list", "--config", str(cfg)])
    cli.chmod(0o755)
    out = capsys.readouterr().out
    assert f"fix: switchboard account check claude-a --config {cfg}" in out
    assert "--accept-login" not in out
    assert (
        main(["account", "check", "claude-a", "--accept-login", "--config", str(cfg)])
        == 2
    )
    err = capsys.readouterr().err
    assert "no login change" in err and "account check claude-a" in err


def test_install_hint_quotes_the_path(tmp_path, monkeypatch, capsys):
    cfg = server_config(tmp_path)
    odd = tmp_path / "acc dir; touch x" / "claude-a"
    accounts = [{"alias": "claude-a", "provider": "claude", "config_dir": str(odd)}]
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": accounts}))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    assert main(["account", "login", "claude-a", "--config", str(cfg)]) == 2
    err = capsys.readouterr().err
    assert f"install -d -o sbworker -m 0700 '{odd}'" in err


def test_check_passes_a_cooling_account_with_a_good_login(
    tmp_path, monkeypatch, capsys
):
    from datetime import timedelta

    cfg, core = logged_in(tmp_path, monkeypatch, capsys)
    until = core.clock() + timedelta(hours=2)
    st.set_typed_cooldown(core, "claude-a", until, "session", "5-hour limit")
    assert main(["account", "check", "claude-a", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "claude-a: cooling (session)" in out and "override:" in out
    # a cooling account with a bad login still fails
    (tmp_path / "claude-a" / ".claude.json").unlink()
    assert main(["account", "check", "claude-a", "--config", str(cfg)]) == 1


def test_account_help_documents_exit_codes(capsys):
    for cmd in ("check", "login", "enable"):
        with pytest.raises(SystemExit):
            main(["account", cmd, "--help"])
        out = capsys.readouterr().out
        assert "exit codes" in out.lower(), cmd
    with pytest.raises(SystemExit):
        main(["account", "check", "--help"])
    out = capsys.readouterr().out
    assert "cooling" in out  # a cooling account with a good login is 0


# M3c final fixes: `account login` follows the monitor's rule. A drifted (or
# duplicate) login that a run switched off is not brought back by a login
# whose check carries no fingerprint (nothing to verify it against).
def test_login_without_a_fingerprint_does_not_bring_back_a_drifted_account(
    tmp_path, monkeypatch, capsys
):
    cfg = setup(tmp_path)
    core = db(tmp_path)
    assert login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch) == 0
    assert login(tmp_path, cfg, "claude-a", "uuid-2", monkeypatch) == 1
    assert st.get_state(core, "claude-a").health == "drift"
    capacity.mark_unusable(core, "claude-a")  # a run failed with `auth`
    login(tmp_path, cfg, "claude-a", "", monkeypatch)  # no account id
    s = st.get_state(core, "claude-a")
    assert not s.usable and s.health != "ok"
    assert capacity.pick_account(core, "claude", ["claude-a"]) != "claude-a"


def test_login_without_a_fingerprint_does_not_bring_back_a_baseline_account(
    tmp_path, monkeypatch, capsys
):
    cfg = setup(tmp_path)
    core = db(tmp_path)
    assert login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch) == 0
    capacity.mark_unusable(core, "claude-a")  # a run failed with `auth`
    assert login(tmp_path, cfg, "claude-a", "", monkeypatch) == 1
    s = st.get_state(core, "claude-a")
    assert not s.usable
    assert "login not verified" in capsys.readouterr().out
    assert login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch) == 0
    assert st.get_state(core, "claude-a").usable


def test_accept_login_refuses_a_login_another_alias_holds(
    tmp_path, monkeypatch, capsys
):
    cfg = setup(tmp_path)
    core = db(tmp_path)
    assert login(tmp_path, cfg, "claude-a", "uuid-1", monkeypatch) == 0
    assert login(tmp_path, cfg, "claude-a", "uuid-2", monkeypatch) == 1  # drift
    assert login(tmp_path, cfg, "claude-b", "uuid-2", monkeypatch) == 0
    before = st.get_state(core, "claude-a")
    capsys.readouterr()
    argv = ["account", "check", "claude-a", "--accept-login", "--config", str(cfg)]
    assert main(argv) == 1
    err = capsys.readouterr().err
    assert "claude-b" in err and "fix: switchboard account login claude-a" in err
    s = st.get_state(core, "claude-a")
    assert (s.health, s.fingerprint) == ("drift", before.fingerprint)
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"


# 077 T5: account review-token --------------------------------------------------


def test_review_token_cli_never_echoes(tmp_path, monkeypatch, capsys):
    import io
    import subprocess

    from switchboard.pr_review import sessions

    token = "sk-ant-oat01-SECRETSECRET"
    cfg = setup(tmp_path)
    seen: list[tuple[list[str], str | None]] = []

    def runner(argv, stdin):
        seen.append((argv, stdin))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sessions, "_security", runner)
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    assert main(["account", "review-token", "claude-a", "--config", str(cfg)]) == 0
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err
    ((argv, stdin),) = seen
    assert argv == ["security", "-i"]  # the token is on stdin, never in argv
    assert token not in " ".join(argv)
    assert stdin == (
        f"add-generic-password -U -s switchboard-review-token -a claude-a -w {token}\n"
    )

    seen.clear()
    assert (
        main(["account", "review-token", "claude-a", "--remove", "--config", str(cfg)])
        == 0
    )
    ((argv, stdin),) = seen
    assert argv[:2] == ["security", "delete-generic-password"]
    assert argv[argv.index("-a") + 1] == "claude-a" and stdin is None


def test_review_token_cli_refuses_bad_input(tmp_path, monkeypatch, capsys):
    import io

    cfg = setup(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
    assert main(["account", "review-token", "claude-a", "--config", str(cfg)]) == 2
    monkeypatch.setattr("sys.stdin", io.StringIO("bad token; rm -rf\n"))
    assert main(["account", "review-token", "claude-a", "--config", str(cfg)]) == 1
    assert "rm -rf" not in capsys.readouterr().err
    assert main(["account", "review-token", "nope", "--config", str(cfg)]) == 2
