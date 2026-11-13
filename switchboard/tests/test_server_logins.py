"""084: server logins. Claude logins survive sudo and fail loudly.

Failure modes, written before the code:
1. On a server sudo's env_reset strips CLAUDE_CODE_OAUTH_TOKEN, so a
   long-lived token never reaches the CLI: `claude-worker` must read
   `<config_dir>/.oauth-token` itself and export it; a token file that is
   readable by others, a symlink or not a token must be refused loudly,
   never used and never echoed.
2. `switchboard account login <alias> --long-lived` must run `claude
   setup-token`, take the token from its output without printing it, and
   hand it to the wrapper on stdin (never argv, never a log line); the
   infra repo detects the feature by `--long-lived` in `account login
   --help`.
3. `account check` read the stored login (`claude auth status`) and called
   a dead login fine (incident 2026-11-05/06): it must send a real one-line
   request through the account's config dir and report a refused one as
   "needs login".
4. The orchestrator only switched accounts on a usage limit: a turn refused
   for its login must mark that account unusable with a clear reason,
   notify the operator once and run the wake on the next account.
5. `account login` never said which email signed in, and kept a login of
   the wrong account: it must name the email and, when accounts.yaml names
   another, refuse and save nothing (the wrong login is logged out again,
   no fingerprint is recorded, no token is written).
"""

import asyncio
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from switchboard import account_cli
from switchboard.cli import main
from switchboard.config import AccountConfig
from switchboard.core import account_state as st
from switchboard.core.account_health import AccountProber, CmdResult
from tests.test_account_cli import _exe, calls, db, setup

DEPLOY = Path(__file__).parent.parent / "deploy"
TOKEN = "sk-ant-oat01-" + "Ab3_-" * 20


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# --- 1. claude-worker reads and stores the long-lived token ----------------


def worker_copy(tmp_path: Path) -> Path:
    """claude-worker with its fixed CLAUDE_BIN replaced by a fake CLI that
    reports (hashed) whether CLAUDE_CODE_OAUTH_TOKEN reached it."""
    fake = _exe(
        tmp_path / "fake-claude",
        f"#!{sys.executable}\n"
        "import hashlib, os, sys\n"
        "t = os.environ.get('CLAUDE_CODE_OAUTH_TOKEN')\n"
        "print('token=' + (hashlib.sha256(t.encode()).hexdigest()[:12] "
        "if t is not None else 'unset'))\n"
        "print('args=' + ' '.join(sys.argv[1:]))\n",
    )
    text = (DEPLOY / "claude-worker").read_text()
    assert "CLAUDE_BIN=/opt/switchboard/claude/claude" in text
    copy = tmp_path / "claude-worker"
    copy.write_text(text.replace("/opt/switchboard/claude/claude", str(fake)))
    return copy


def run_worker(copy: Path, root: Path, alias: str, *args: str, stdin: str = ""):
    return subprocess.run(
        ["bash", str(copy), *args],
        env={
            "PATH": os.environ["PATH"],
            "SB_ACCOUNTS_ROOT": str(root),
            "CLAUDE_CONFIG_DIR": str(root / alias),
        },
        input=stdin,
        capture_output=True,
        text=True,
    )


def account_root(tmp_path: Path) -> Path:
    root = tmp_path / "accounts"
    (root / "a").mkdir(parents=True)
    (root / "a").chmod(0o700)
    return root


def put_token(root: Path, text: str, mode: int = 0o600) -> Path:
    f = root / "a" / ".oauth-token"
    f.write_text(text)
    f.chmod(mode)
    return f


def test_claude_worker_exports_the_token_file(tmp_path):
    copy, root = worker_copy(tmp_path), account_root(tmp_path)
    none = run_worker(copy, root, "a", "-p", "hi")
    assert none.returncode == 0, none.stderr
    assert "token=unset" in none.stdout
    put_token(root, TOKEN + "\n")
    ok = run_worker(copy, root, "a", "-p", "hi")
    assert ok.returncode == 0, ok.stderr
    assert f"token={sha(TOKEN)}" in ok.stdout
    assert "args=-p hi" in ok.stdout
    assert TOKEN not in ok.stdout + ok.stderr


@pytest.mark.parametrize(
    "label",
    ["group readable", "world readable", "symlink", "not a token", "two lines"],
)
def test_claude_worker_refuses_a_bad_token_file_loudly(tmp_path, label):
    copy, root = worker_copy(tmp_path), account_root(tmp_path)
    if label == "group readable":
        put_token(root, TOKEN, 0o640)
    elif label == "world readable":
        put_token(root, TOKEN, 0o604)
    elif label == "symlink":
        other = tmp_path / "elsewhere"
        other.write_text(TOKEN)
        other.chmod(0o600)
        (root / "a" / ".oauth-token").symlink_to(other)
    elif label == "not a token":
        put_token(root, "hello world; rm -rf /")
    else:
        put_token(root, TOKEN + "\n" + TOKEN + "\n")
    proc = run_worker(copy, root, "a", "-p", "hi")
    assert proc.returncode == 64, (label, proc.stdout, proc.stderr)
    assert "token=" not in proc.stdout, label  # the CLI never ran
    assert proc.stderr.startswith("claude-worker: "), label
    assert ".oauth-token" in proc.stderr, label
    assert TOKEN not in proc.stderr
    # fix round 1: the refusal names the exact command that removes the file
    real = os.path.realpath(root / "a")
    assert f"rm -f -- {real}/.oauth-token" in proc.stderr, (label, proc.stderr)


@pytest.mark.parametrize(
    "args", [("auth", "login"), ("auth", "logout"), ("setup-token",)]
)
def test_a_bad_token_file_never_blocks_the_login_that_replaces_it(tmp_path, args):
    # fix round 1: the commands that make a new login run without the token
    copy, root = worker_copy(tmp_path), account_root(tmp_path)
    put_token(root, "hello world", 0o644)
    proc = run_worker(copy, root, "a", *args)
    assert proc.returncode == 0, proc.stderr
    assert "token=unset" in proc.stdout  # never exported to a login
    put_token(root, TOKEN)
    good = run_worker(copy, root, "a", *args)
    assert "token=unset" in good.stdout  # a good one is not exported either


def test_bad_token_file_does_not_block_account_login(tmp_path, monkeypatch, capsys):
    """fix round 1, end to end through the real wrapper: a server whose
    .oauth-token is bad can still be logged in again, and the plain login
    removes the bad file."""
    copy, root = worker_copy(tmp_path), account_root(tmp_path)
    put_token(root, "garbage", 0o644)
    assert run_worker(copy, root, "a", "-p", "hi").returncode == 64
    assert run_worker(copy, root, "a", "auth", "login").returncode == 0
    gone = run_worker(copy, root, "a", "--sb-store-token", stdin="\n")
    assert gone.returncode == 0 and not (root / "a" / ".oauth-token").exists()
    assert run_worker(copy, root, "a", "-p", "hi").returncode == 0


def test_claude_worker_store_removes_its_temp_file_on_any_failure(tmp_path):
    # fix round 1: a write that fails (file size limit 0) leaves no temp file
    copy, root = worker_copy(tmp_path), account_root(tmp_path)
    proc = subprocess.run(
        ["bash", "-c", f"ulimit -f 0; exec bash {copy} --sb-store-token"],
        env={
            "PATH": os.environ["PATH"],
            "SB_ACCOUNTS_ROOT": str(root),
            "CLAUDE_CONFIG_DIR": str(root / "a"),
        },
        input=TOKEN + "\n",
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert TOKEN not in proc.stderr
    assert list((root / "a").iterdir()) == []


def test_claude_worker_stores_the_token_from_stdin(tmp_path):
    copy, root = worker_copy(tmp_path), account_root(tmp_path)
    proc = run_worker(copy, root, "a", "--sb-store-token", stdin=TOKEN + "\n")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "" and TOKEN not in proc.stderr
    f = root / "a" / ".oauth-token"
    assert f.read_text().strip() == TOKEN
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert [p.name for p in (root / "a").iterdir()] == [".oauth-token"]  # no temp
    # the stored token is the one the next CLI start gets
    assert f"token={sha(TOKEN)}" in run_worker(copy, root, "a", "x").stdout
    # an empty line removes it (a plain `account login` replaced it)
    gone = run_worker(copy, root, "a", "--sb-store-token", stdin="\n")
    assert gone.returncode == 0 and not f.exists()
    again = run_worker(copy, root, "a", "--sb-store-token", stdin="\n")
    assert again.returncode == 0  # nothing to remove is fine


@pytest.mark.parametrize(
    "stdin", ["not-a-token\n", "sk-ant-oat01-short\n", f"{TOKEN} extra\n"]
)
def test_claude_worker_store_refuses_what_is_not_a_token(tmp_path, stdin):
    copy, root = worker_copy(tmp_path), account_root(tmp_path)
    proc = run_worker(copy, root, "a", "--sb-store-token", stdin=stdin)
    assert proc.returncode == 64, proc.stderr
    assert proc.stdout == "" and "token=" not in proc.stdout
    assert stdin.strip() not in proc.stderr
    assert not (root / "a" / ".oauth-token").exists()
    extra = run_worker(copy, root, "a", "--sb-store-token", "x", stdin=TOKEN)
    assert extra.returncode == 64


def test_claude_worker_prints_only_the_signed_in_email(tmp_path):
    copy, root = worker_copy(tmp_path), account_root(tmp_path)
    (root / "a" / ".claude.json").write_text(
        json.dumps(
            {
                "oauthAccount": {"accountUuid": "u-1", "emailAddress": "a@x.io"},
                "secret": "s3cr3t",
            }
        )
    )
    proc = run_worker(copy, root, "a", "--sb-email")
    assert (proc.returncode, proc.stdout) == (0, "a@x.io\n"), proc.stderr
    assert "u-1" not in proc.stderr and "s3cr3t" not in proc.stderr
    (root / "a" / ".claude.json").write_text("{}")
    none = run_worker(copy, root, "a", "--sb-email")
    assert none.returncode == 1 and none.stdout == ""
    assert run_worker(copy, root, "a", "--sb-email", "x").returncode == 64


# --- 3. account check sends a real request ----------------------------------

# The fake CLI keeps a stored login as .claude.json (auth status reads it,
# like the real one). `dead` is the 2026-11-05 incident: the stored login is
# still there, but the server refuses every request with it.
FAKE_CLAUDE = """#!{py}
import json, os, sys
d = os.environ["CLAUDE_CONFIG_DIR"]
args = sys.argv[1:]
f = os.path.join(d, ".claude.json")
with open(os.path.join(d, "calls.log"), "a") as log:
    log.write(json.dumps({{"args": args, "env": sorted(os.environ)}}) + "\\n")
if args[:2] == ["auth", "login"]:
    uuid = open(os.path.join(d, "next_uuid")).read().strip()
    email = open(os.path.join(d, "next_email")).read().strip()
    json.dump({{"oauthAccount": {{"accountUuid": uuid, "emailAddress": email}}}},
              open(f, "w"))
elif args[:2] == ["auth", "logout"]:
    if os.path.exists(f):
        os.remove(f)
elif args[:2] == ["auth", "status"]:
    on = os.path.exists(f)
    print(json.dumps({{"loggedIn": on, "subscriptionType": "max"}}))
    sys.exit(0 if on else 1)
elif args[:1] == ["-p"]:
    if os.path.exists(os.path.join(d, "dead")) or not os.path.exists(f):
        print(json.dumps({{"type": "result", "is_error": True,
                           "api_error_status": 401,
                           "result": "Failed to authenticate. API Error: 401"}}))
        sys.exit(1)
    print(json.dumps({{"type": "result", "is_error": False, "result": "OK"}}))
"""


def live_setup(tmp_path, emails=None):
    cfg = setup(tmp_path)
    _exe(tmp_path / "claude", FAKE_CLAUDE.format(py=sys.executable))
    if emails:
        accounts = yaml.safe_load((cfg / "accounts.yaml").read_text())["accounts"]
        for a in accounts:
            if a["alias"] in emails:
                a["email"] = emails[a["alias"]]
        (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": accounts}))
    return cfg


def do_login(tmp_path, cfg, alias, monkeypatch, *, uuid="u-1", email="a@x.io"):
    (tmp_path / alias / "next_uuid").write_text(uuid)
    (tmp_path / alias / "next_email").write_text(email)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    return main(["account", "login", alias, "--config", str(cfg)])


def test_check_sends_a_real_request_and_catches_a_dead_login(
    tmp_path, monkeypatch, capsys
):
    cfg = live_setup(tmp_path)
    assert do_login(tmp_path, cfg, "claude-a", monkeypatch) == 0
    capsys.readouterr()
    assert main(["account", "check", "claude-a", "--config", str(cfg)]) == 0
    assert any(c["args"][:1] == ["-p"] for c in calls(tmp_path, "claude-a"))
    (tmp_path / "claude-a" / "dead").touch()  # auth status still says logged in
    assert main(["account", "check", "claude-a", "--config", str(cfg)]) == 1
    out = capsys.readouterr().out
    assert "claude-a: needs login" in out
    assert "fix: switchboard account login claude-a" in out
    s = st.get_state(db(tmp_path), "claude-a")
    assert s.health == "auth" and not s.usable
    assert "real request" in (s.health_detail or "")


async def test_live_probe_runs_one_minimal_prompt_in_the_account_dir(tmp_path):
    from tests.test_account_health import acct, make_config

    seen: list[tuple[list[str], dict[str, str]]] = []

    async def runner(argv, env, timeout):
        seen.append((list(argv), dict(env)))
        if "auth" in argv:
            return CmdResult(0, json.dumps({"loggedIn": True}), "")
        return CmdResult(0, json.dumps({"is_error": False, "result": "OK"}), "")

    cfg = make_config(tmp_path, tmp_path / "claude")
    live = AccountProber(cfg, runner, live=True)
    r = await live.probe(acct(cfg, "claude-a"))
    assert r.status == "ok"
    prompt = [(a, e) for a, e in seen if "-p" in a]
    assert len(prompt) == 1
    argv, env = prompt[0]
    assert env["CLAUDE_CONFIG_DIR"] == str(acct(cfg, "claude-a").config_dir)
    assert "--no-session-persistence" in argv
    assert argv[argv.index("--tools") + 1] == ""  # no tool can run
    # the tick's probe (not live) never spends a request
    seen.clear()
    await AccountProber(cfg, runner).probe(acct(cfg, "claude-a"))
    assert not [a for a, _ in seen if "-p" in a]


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        (
            CmdResult(
                1,
                json.dumps(
                    {
                        "is_error": True,
                        "api_error_status": 401,
                        "result": "OAuth access token is invalid.",
                    }
                ),
                "",
            ),
            "auth",
        ),
        (
            CmdResult(
                1,
                json.dumps(
                    {
                        "is_error": True,
                        "api_error_status": None,
                        "result": "Not logged in · Please run /login",
                    }
                ),
                "",
            ),
            "auth",
        ),
        (
            CmdResult(
                1,
                json.dumps(
                    {
                        "is_error": True,
                        "api_error_status": 429,
                        "result": "You've hit your session limit",
                    }
                ),
                "",
            ),
            "ok",
        ),
        (CmdResult(1, "proxy said no", ""), "error"),
        (CmdResult(124, "", "", timed_out=True), "error"),
    ],
)
async def test_live_probe_reads_the_reply(tmp_path, reply, status):
    from tests.test_account_health import acct, make_config

    async def runner(argv, env, timeout):
        if "auth" in argv:
            return CmdResult(0, json.dumps({"loggedIn": True}), "")
        return reply

    cfg = make_config(tmp_path, tmp_path / "claude")
    r = await AccountProber(cfg, runner, live=True).probe(acct(cfg, "claude-a"))
    assert r.status == status
    assert "proxy said no" not in r.detail  # never the CLI's own output


# --- 5. account login names the email and refuses a wrong one -------------


def test_login_names_the_email_that_signed_in(tmp_path, monkeypatch, capsys):
    cfg = live_setup(tmp_path, {"claude-a": "A@x.io"})
    assert do_login(tmp_path, cfg, "claude-a", monkeypatch, email="a@x.io") == 0
    out = capsys.readouterr().out
    assert "signed in as a@x.io" in out
    assert "claude-a: ok" in out


def test_login_with_the_wrong_email_is_refused_and_saves_nothing(
    tmp_path, monkeypatch, capsys
):
    cfg = live_setup(tmp_path, {"claude-a": "a@x.io"})
    code = do_login(tmp_path, cfg, "claude-a", monkeypatch, email="b@y.io")
    assert code == 1
    captured = capsys.readouterr()
    assert "signed in as b@y.io" in captured.out + captured.err
    assert "a@x.io" in captured.err and "nothing was saved" in captured.err
    args = [c["args"] for c in calls(tmp_path, "claude-a")]
    assert ["auth", "logout"] in args  # the wrong login is removed again
    assert not (tmp_path / "claude-a" / ".claude.json").exists()
    s = st.get_state(db(tmp_path), "claude-a")
    assert s.fingerprint is None  # never recorded as this alias's login


def test_email_is_for_claude_accounts_only(tmp_path):
    with pytest.raises(ValueError, match="email"):
        AccountConfig(
            alias="codex-a", provider="codex", config_dir=tmp_path, email="a@x.io"
        )
    a = AccountConfig(
        alias="claude-a", provider="claude", config_dir=tmp_path, email="a@x.io"
    )
    assert a.email == "a@x.io"


# --- 2. account login --long-lived --------------------------------------------


def test_login_help_lists_long_lived(capsys):
    with pytest.raises(SystemExit):
        main(["account", "login", "--help"])
    assert "--long-lived" in capsys.readouterr().out


def test_long_lived_needs_a_server(tmp_path, monkeypatch, capsys):
    cfg = live_setup(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    code = main(["account", "login", "claude-a", "--long-lived", "--config", str(cfg)])
    assert code == 2
    assert "server" in capsys.readouterr().err
    assert calls(tmp_path, "claude-a") == []


# A fake `worker-cli` for server mode: the account dir is the fake
# CLAUDE_CONFIG_DIR. `setup-token` prints the token like the real CLI's
# screen; `--sb-store-token` and `--sb-email` act like claude-worker's.
FAKE_WORKER = """#!{py}
import json, os, sys
d = os.environ["CLAUDE_CONFIG_DIR"]
args = sys.argv[1:]
f = os.path.join(d, ".claude.json")
tok = os.path.join(d, ".oauth-token")
with open(os.path.join(d, "calls.log"), "a") as log:
    log.write(json.dumps({{"args": args, "env": sorted(os.environ)}}) + "\\n")
if args[:2] == ["auth", "login"]:
    e = os.path.join(d, "next_email")
    email = open(e).read().strip() if os.path.exists(e) else "a@x.io"
    json.dump({{"oauthAccount": {{"accountUuid": "u-1",
                                 "emailAddress": email}}}}, open(f, "w"))
elif args[:2] == ["auth", "logout"]:
    if os.path.exists(f):
        os.remove(f)
elif args == ["setup-token"]:
    sys.stdout.write("Paste code here > ")
    sys.stdout.flush()
    print("\\n\\u2713 Long-lived authentication token created successfully!")
    print("Your OAuth token (valid for 1 year):")
    t = {token!r}
    # colour codes inside the token, as a terminal UI may put them
    print("\\x1b[33m" + t[:20] + "\\x1b[1m" + t[20:40] + "\\x1b]8;;\\x07"
          + t[40:] + "\\x1b[39m")
    print("Store this token securely.")
elif args == ["--sb-store-token"]:
    line = sys.stdin.readline().strip()
    if line:
        open(tok, "w").write(line + "\\n")
    elif os.path.exists(tok):
        os.remove(tok)
elif args == ["--sb-email"]:
    print(json.load(open(f))["oauthAccount"]["emailAddress"])
elif args == ["--sb-fingerprint"]:
    print(json.load(open(f))["oauthAccount"]["accountUuid"])
elif args[:2] == ["auth", "status"]:
    on = os.path.exists(f) or os.path.exists(tok)
    print(json.dumps({{"loggedIn": on}}))
    sys.exit(0 if on else 1)
elif args[:1] == ["-p"]:
    print(json.dumps({{"is_error": False, "result": "OK"}}))
"""


def server_setup(tmp_path, monkeypatch):
    worker = _exe(
        tmp_path / "worker-cli",
        FAKE_WORKER.format(py=sys.executable, token=TOKEN),
    )
    cfg = setup(tmp_path, extra={"worker_user": "sbworker", "worker_cli": str(worker)})
    accounts = yaml.safe_load((cfg / "accounts.yaml").read_text())["accounts"]
    accounts[0]["email"] = "a@x.io"
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": accounts}))
    # no egress namespace in a test
    monkeypatch.setattr(AccountProber, "egress_env", lambda self: {})
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    return cfg


def test_long_lived_login_stores_the_token_without_showing_it(
    tmp_path, monkeypatch, capsys
):
    cfg = server_setup(tmp_path, monkeypatch)
    real = account_cli.capture_token

    def capture(argv, env):
        # the operator's terminal: the pasted code arrives on stdin
        r, w = os.pipe()
        os.write(w, b"the-code\n")
        os.close(w)
        try:
            return real(argv, env, stdin_fd=r)
        finally:
            os.close(r)

    monkeypatch.setattr(account_cli, "capture_token", capture)
    code = main(["account", "login", "claude-a", "--long-lived", "--config", str(cfg)])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert TOKEN not in captured.out + captured.err
    assert "signed in as a@x.io" in captured.out
    assert "token hidden" in captured.out  # the screen is relayed, masked
    assert (tmp_path / "claude-a" / ".oauth-token").read_text().strip() == TOKEN
    log = calls(tmp_path, "claude-a")
    args = [c["args"] for c in log]
    assert ["auth", "login"] in args and ["setup-token"] in args
    assert ["--sb-store-token"] in args
    assert not [a for a in args if any(TOKEN in x for x in a)]  # never argv
    assert any(a[:1] == ["-p"] for a in args)  # proven by a real request
    assert args.index(["setup-token"]) > args.index(["--sb-email"])
    s = st.get_state(db(tmp_path), "claude-a")
    assert (s.health, s.usable) == ("ok", True)
    # fix round 1: the token's own account cannot be read, so the operator is
    # warned before setup-token to sign in as the same email again
    out = captured.out
    warning = "sign in as a@x.io again, same browser profile"
    assert warning in out
    assert out.index(warning) < out.index("[token hidden]")


def test_wrong_email_says_an_old_token_still_works(tmp_path, monkeypatch, capsys):
    """fix round 1: on a server whose old .oauth-token stays, the wrong-email
    message must not claim the account is logged out."""
    cfg = server_setup(tmp_path, monkeypatch)
    (tmp_path / "claude-a" / ".oauth-token").write_text(TOKEN + "\n")
    (tmp_path / "claude-a" / "next_email").write_text("b@y.io")
    monkeypatch.setattr(account_cli, "_interactive", _fake_interactive)
    assert main(["account", "login", "claude-a", "--config", str(cfg)]) == 1
    err = capsys.readouterr().err
    assert "refused" in err and "a@x.io" in err
    assert "earlier long-lived token" in err and "still used" in err
    assert (tmp_path / "claude-a" / ".oauth-token").exists()  # not touched


def test_wrong_email_without_a_token_says_logged_out(tmp_path, monkeypatch, capsys):
    cfg = server_setup(tmp_path, monkeypatch)
    (tmp_path / "claude-a" / "next_email").write_text("b@y.io")
    monkeypatch.setattr(account_cli, "_interactive", _fake_interactive)
    assert main(["account", "login", "claude-a", "--config", str(cfg)]) == 1
    err = capsys.readouterr().err
    assert "logged out" in err and "earlier long-lived token" not in err


def test_plain_login_on_a_server_removes_an_old_token(tmp_path, monkeypatch, capsys):
    cfg = server_setup(tmp_path, monkeypatch)
    (tmp_path / "claude-a" / ".oauth-token").write_text(TOKEN + "\n")
    monkeypatch.setattr(
        account_cli, "_interactive", lambda argv, env: _fake_interactive(argv, env)
    )
    assert main(["account", "login", "claude-a", "--config", str(cfg)]) == 0
    assert not (tmp_path / "claude-a" / ".oauth-token").exists()


def _fake_interactive(argv, env):
    return subprocess.run(list(argv), env=dict(env)).returncode


def test_token_capture_masks_the_token_and_returns_it(tmp_path):
    script = _exe(
        tmp_path / "screen",
        f"#!{sys.executable}\n"
        "import sys\n"
        "code = sys.stdin.readline().strip()\n"
        "print('got ' + code)\n"
        f"sys.stdout.write({TOKEN[:9]!r}); sys.stdout.flush()\n"
        # colour codes inside the token (fix round 1)
        f"sys.stdout.write({TOKEN[9:30]!r} + '\\x1b[1;33m'); sys.stdout.flush()\n"
        f"sys.stdout.write('\\x1b'); sys.stdout.flush()\n"
        f"print(']8;;\\x07' + {TOKEN[30:]!r} + '\\x1b[0m')\n"
        "print('done')\n",
    )
    out = io.StringIO()
    r, w = os.pipe()
    os.write(w, b"the-code\n")
    os.close(w)
    try:
        code, token = account_cli.capture_token(
            [str(script)], {"PATH": os.environ["PATH"]}, stdin_fd=r, out=out
        )
    finally:
        os.close(r)
    assert (code, token) == (0, TOKEN)
    shown = out.getvalue()
    assert "got the-code" in shown and "done" in shown
    assert TOKEN not in shown and TOKEN[9:30] not in shown
    assert TOKEN[30:] not in shown and TOKEN[:9] not in shown
    assert "[token hidden]" in shown


# --- 4. the orchestrator switches accounts on a login error ----------------


def test_brain_reads_a_login_error():
    from switchboard.orchestrator.claude_brain import _login_failed
    from tests.test_claude_brain import result

    assert _login_failed(result(is_error=True, api_error_status=401, result="x"))
    assert _login_failed(
        result(is_error=True, result="Not logged in · Please run /login")
    )
    assert _login_failed(
        result(is_error=True, result="OAuth token has expired. Please run /login")
    )
    assert not _login_failed(result(is_error=True, api_error_status=429, result="x"))
    # fix round 1: a 403 is a login failure only when its body is an auth error
    assert _login_failed(
        result(
            is_error=True,
            api_error_status=403,
            result='API Error: 403 {"type":"authentication_error"}',
        )
    )
    assert not _login_failed(
        result(
            is_error=True,
            api_error_status=403,
            result='Failed to authenticate. API Error: 403 {"type":"permission_error",'
            '"message":"Request not allowed"}',
        )
    )
    assert not _login_failed(result(is_error=True, api_error_status=500, result="x"))
    assert not _login_failed(result(is_error=False, api_error_status=401))
    assert not _login_failed(result(is_error=True, result="tool failed"))


async def test_orchestrator_moves_to_the_next_account_on_a_login_error(
    tmp_path, config
):
    from switchboard.core import capacity
    from switchboard.core.service import Core
    from switchboard.core.store import connect
    from switchboard.orchestrator.account import OrchestratorAccounts
    from switchboard.orchestrator.agent import BrainReply, Orchestrator, WakeEvent
    from tests.test_orchestrator import FakeBrain

    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    accounts = OrchestratorAccounts(core, config, lambda account: None)
    refused = BrainReply(
        None, True, "Failed to authenticate. API Error: 401", login_failed=True
    )
    brain = FakeBrain([refused, BrainReply("s-2", False, "handled")])
    warnings: list[str] = []

    async def warn(text: str) -> None:
        warnings.append(text)

    orch = Orchestrator(core, brain, warn_user=warn, accounts=accounts)
    try:
        await orch.handle(WakeEvent("user_message", "hello"))
        assert len(brain.prompts) == 2  # ran again, on the next account
        assert accounts.current() == "claude-b"
        a = st.get_state(core, "claude-a")
        assert not a.usable and a.health == "auth"
        reason = capacity._off_reason(core, a)
        assert reason is not None and "login" in reason
        # one notice with the fix (the switch line names the reason only)
        fixes = [w for w in warnings if "account login claude-a" in w]
        assert len(fixes) == 1, warnings
        events = core.events_for("account", "claude-a")
        assert any(e["kind"] == "account.unusable" for e in events)
    finally:
        await orch.close()


def _orch(tmp_path, config, replies):
    from switchboard.core import capacity
    from switchboard.core.service import Core
    from switchboard.core.store import connect
    from switchboard.orchestrator.account import OrchestratorAccounts
    from switchboard.orchestrator.agent import Orchestrator
    from tests.test_orchestrator import FakeBrain

    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    accounts = OrchestratorAccounts(core, config, lambda account: None)
    brain = FakeBrain(replies)
    warnings: list[str] = []

    async def warn(text: str) -> None:
        warnings.append(text)

    orch = Orchestrator(core, brain, warn_user=warn, accounts=accounts)
    return core, accounts, brain, orch, warnings


def _refused():
    from switchboard.orchestrator.agent import BrainReply

    return BrainReply(None, True, "Failed to authenticate. 401", login_failed=True)


async def test_every_account_refused_is_an_api_incident_not_n_logouts(tmp_path, config):
    """fix round 1: when two different accounts fail with a login error in
    one wake, the API is refusing requests: no account stays switched off,
    the loop stops, and the operator hears it once (not once per account,
    not once per wake)."""
    from switchboard.orchestrator.agent import API_REFUSING, WakeEvent

    core, _accounts, brain, orch, warnings = _orch(
        tmp_path, config, [_refused() for _ in range(6)]
    )
    try:
        # not user messages: a failed one is kept and defers the next wake
        await orch.handle(WakeEvent("events", "a run went idle"))
        assert len(brain.prompts) == 2  # bounded: one try per account
        for alias in ("claude-a", "claude-b"):
            s = st.get_state(core, alias)
            assert s.usable and s.health != "auth", alias
        assert len(warnings) == 1, warnings
        assert API_REFUSING in warnings[0]
        await orch.handle(WakeEvent("events", "another run went idle"))
        assert len(brain.prompts) == 4
        assert len(warnings) == 1, warnings  # still the one notice
        events = [e["kind"] for e in core.events_for("orchestrator", "orchestrator")]
        assert events.count("orchestrator.api_refusing") == 1
    finally:
        await orch.close()


async def test_second_wake_after_a_switch_off_repeats_no_notice(tmp_path, config):
    from switchboard.orchestrator.agent import BrainReply, WakeEvent

    _core, accounts, brain, orch, warnings = _orch(
        tmp_path,
        config,
        [
            _refused(),
            BrainReply("s-1", False, "ok"),
            BrainReply("s-1", False, "ok"),
        ],
    )
    try:
        await orch.handle(WakeEvent("user_message", "one"))
        await orch.handle(WakeEvent("user_message", "two"))
        assert len(brain.prompts) == 3
        about_a = [w for w in warnings if "claude-a" in w]
        assert len(about_a) == 1, warnings
        # the same account reported again (it is already off): nothing new
        accounts.core.set_kv("orchestrator.account", "claude-a")
        orch._note_login()
        await orch._say_login_notices()
        assert len([w for w in warnings if "claude-a" in w]) == 1, warnings
    finally:
        await orch.close()


def test_live_check_brings_back_an_orchestrator_switch_off(
    tmp_path, monkeypatch, capsys
):
    """fix round 1: ORCH_LOGIN_REFUSED is cleared by a probe that sent a
    real request (`account check`, `account login`), never by the cheap
    tick probe (a stale "logged in" status)."""
    from switchboard.config import load_config
    from switchboard.core.account_state import ORCH_LOGIN_REFUSED
    from switchboard.core.health_monitor import HealthMonitor

    cfg = live_setup(tmp_path)
    assert do_login(tmp_path, cfg, "claude-a", monkeypatch) == 0
    core = db(tmp_path)
    st.record_health(core, "claude-a", "auth", ORCH_LOGIN_REFUSED)
    st.set_usable(core, "claude-a", False, ORCH_LOGIN_REFUSED)
    config = load_config(cfg)
    tick = HealthMonitor(core, config.accounts, AccountProber(config))

    def prompts() -> int:
        return sum(c["args"][:1] == ["-p"] for c in calls(tmp_path, "claude-a"))

    before = prompts()
    asyncio.run(tick.check({"claude-a"}))
    assert not st.get_state(core, "claude-a").usable  # the tick never clears it
    assert prompts() == before  # and spends no request
    capsys.readouterr()
    assert main(["account", "check", "claude-a", "--config", str(cfg)]) == 0
    s = st.get_state(db(tmp_path), "claude-a")
    assert s.usable and s.health == "ok"
