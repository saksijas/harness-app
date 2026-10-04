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
5. `list` never probes (it must work while a provider is down) and never
   prints a path, a token or a fingerprint beyond 8 characters;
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
    assert "same login as claude-a" in out and "fix:" in out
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


def test_list_never_probes_and_shows_fix_lines(tmp_path, capsys):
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
    assert "claude-a" in out and "ready" in out
    assert (
        "disabled" in out
        and f"fix: switchboard account enable claude-b --config {cfg}" in out
    )
    assert str(tmp_path / "claude-a") not in out  # no account directories
    assert calls(tmp_path, "claude-a") == [] and calls(tmp_path, "claude-b") == []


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
