"""End-to-end: `switchboard github login|status|logout`, `GET /api/github`
and doctor's GitHub fix line (M3c github login).

What is real: the CLI (`cli.main`), the interactive login's subprocess (the
operator's terminal: stdout/stderr inherited, captured here at the fd
level), the config append, load_config, the HTTP API and doctor's
`github_checks` with its real runner. What is fake, only at the external
boundary: the `gh` executable on PATH (it writes a `hosts.yml` with a fake
token, and its `auth status` prints that token unmasked on purpose, so an
echo of gh's output would show up), and in the server-mode part the OS
user the command runs as (`github_setup.current_user`) and the server
default directory (`github_setup.SERVER_GH_DIR`, a temp dir: tests cannot
create /srv).

Failure modes, written down before the code:
1. The token reaches the terminal, the config, the API or doctor's output
   (gh's own output echoed back, an error that quotes hosts.yml).
2. A GH_TOKEN / GITHUB_TOKEN in the operator's shell is passed to `gh auth
   login` (gh then refuses, or the token, not the login, ends up used), or
   it is silently ignored with no word to the operator.
3. The login runs in the wrong directory: ~/.config/gh, or with no
   GH_CONFIG_DIR at all; the laptop default is not <state dir>/gh; the
   directory is created group/world readable.
4. On a server it runs as root or as another user: the directory or
   hosts.yml ends up owned by the wrong user (the daemon cannot read it, or
   a worker can). Expected: refused before anything runs, with the exact
   `install -d` and `sudo -u <daemon user>` lines.
5. The config append loses comments or other keys, writes a file the daemon
   cannot load, keeps no backup, appends twice on a second login, or writes
   into a root-owned /etc/switchboard. Expected: text-preserving, atomic,
   backed up, validated by reloading; a read-only config gets the exact line
   to add.
6. Ctrl-C mid-login prints a traceback or is reported as success; a failed
   or interrupted login touches the config; no terminal hangs.
7. `status` says signed in when gh says not (or the reverse), hides a loose
   directory mode or a token env, or exits 0 when signed out.
8. `logout` runs without --yes, deletes the directory, or leaves the login.
9. `GET /api/github` leaks the token or gh's output, runs gh on every
   request, or has no fix when signed out; doctor still prints the raw gh
   incantation instead of `switchboard github login`.

The ordered transcript is compared with
artifacts/m3c_github_login.e2e.json; set SWITCHBOARD_UPDATE_ARTIFACTS=1 to
rewrite it after an intended change.
"""

import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard import doctor
from switchboard.cli import main
from switchboard.config import load_config
from switchboard.core import github_setup
from switchboard.core.github import github_auth
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web import github_status
from switchboard.web.api import api_router, install_error_handlers
from tests.e2e.test_m1_flow import H, Transcript

ARTIFACT = Path(__file__).parent / "artifacts" / "m3c_github_login.e2e.json"
TOKEN = "gho_FAKE_SECRET_TOKEN_0123456789"

# gh at the external boundary. Every call is logged (argv, whether a token
# name or GH_PROMPT_DISABLED reached it, its GH_CONFIG_DIR) to @LOG@.
FAKE_GH = """#!@PY@
import json, os, signal, sys, time
a = sys.argv[1:]
d = os.environ.get("GH_CONFIG_DIR")
log = {"argv": a, "gh_config_dir": d,
       "token_envs": sorted(k for k in os.environ if k in (
           "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
           "GITHUB_ENTERPRISE_TOKEN")),
       "prompt_disabled": "GH_PROMPT_DISABLED" in os.environ,
       "switchboard_envs": sorted(k for k in os.environ if k.startswith("SWITCHBOARD"))}
open(@LOG@, "a").write(json.dumps(log) + "\\n")
if not d:
    sys.exit(3)
hosts = os.path.join(d, "hosts.yml")
mode_file = os.path.join(os.path.dirname(@LOG@), "login_mode")
mode = open(mode_file).read().strip() if os.path.exists(mode_file) else "ok"
def signed_in():
    return os.path.exists(hosts) and "oauth_token" in open(hosts).read()
if a[:2] == ["auth", "login"]:
    if mode == "fail":
        sys.stderr.write("error: authentication failed\\n")
        sys.exit(1)
    if mode == "interrupt":
        os.kill(os.getppid(), signal.SIGINT)
        time.sleep(5)
        sys.exit(130)
    print("! First copy your one-time code: ABCD-1234")
    with open(hosts, "w") as f:
        f.write("github.com:\\n    oauth_token: @TOKEN@\\n    user: octo\\n"
                "    git_protocol: https\\n")
    print("✓ Logged in as octo")
    sys.exit(0)
if a[:2] == ["auth", "status"]:
    if not signed_in():
        sys.stderr.write("You are not logged into any GitHub hosts.\\n")
        sys.exit(1)
    print("github.com")
    print("  ✓ Logged in to github.com account octo (" + hosts + ")")
    print("  - Active account: true")
    print("  - Git operations protocol: https")
    print("  - Token: @TOKEN@")
    print("  - Token scopes: 'gist', 'read:org', 'repo'")
    sys.exit(0)
if a[:2] == ["api", "user"]:
    if not signed_in():
        sys.exit(1)
    print(json.dumps({"login": "octo", "id": 1, "token": "@TOKEN@"}))
    sys.exit(0)
if a[:2] == ["auth", "logout"]:
    if not signed_in():
        sys.exit(1)
    open(hosts, "w").write("{}\\n")
    print("✓ Logged out of github.com account octo")
    sys.exit(0)
sys.exit(2)
"""

SETTINGS_TEXT = """\
# Switchboard settings (laptop). Hand edits are fine.
db_path: {state}/sb.db
worktree_root: {wt}
tailscale_login: me@example.com   # who may open the dashboard
dashboard_dir: {tmp}/no-dashboard
# GitHub: `switchboard github login` adds gh_config_dir below.
"""


def fake_gh(bin_dir: Path, log: Path) -> Path:
    gh = bin_dir / "gh"
    gh.write_text(
        FAKE_GH.replace("@PY@", sys.executable)
        .replace("@LOG@", repr(str(log)))
        .replace("@TOKEN@", TOKEN)
    )
    gh.chmod(0o755)
    return gh


def gh_calls(log: Path) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    return [json.loads(x) for x in log.read_text().splitlines()]


def lines(text: str) -> list[str]:
    return [x.rstrip() for x in text.splitlines() if x.strip()]


def stamped(text: str) -> str:
    """The backup's UTC stamp and this machine's uid, made stable."""
    text = re.sub(r"\.bak-\d{8}T\d{6}Z", ".bak-<stamp>", text)
    return text.replace(f"uid {os.getuid()},", "uid <me>,")


def mode(path: Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


def api_client(cfg: Path, hint: str) -> tuple[TestClient, FastAPI]:
    config = load_config(cfg)
    core = Core(connect(config.settings.db_path))
    manager = RunManager(core, config, {"claude": FakeRuntime()})
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(
        api_router(manager, github=github_auth(config), config_hint=hint),
        prefix="/api",
    )
    return TestClient(app), app


def test_m3c_github_login_flow(tmp_path: Path, monkeypatch, capfd) -> None:
    tr = Transcript(tmp_path)
    bin_dir, home, state = tmp_path / "bin", tmp_path / "home", tmp_path / "state"
    for d in (bin_dir, home, state):
        d.mkdir()
    log = tmp_path / "gh-calls.jsonl"
    fake_gh(bin_dir, log)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GH_TOKEN", "ghp_FROM_THE_SHELL")  # must never reach gh
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "bot-secret")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_CONFIG_DIR", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(github_status, "CACHE_SECONDS", 300.0)

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    settings_text = SETTINGS_TEXT.format(state=state, wt=tmp_path / "wt", tmp=tmp_path)
    (cfg / "switchboard.yaml").write_text(settings_text)
    (cfg / "accounts.yaml").write_text("accounts: []\n")
    (cfg / "repos.yaml").write_text("repos: []\n")
    hint = str(cfg)
    gh_dir = state / "gh"
    every_output: list[str] = []

    def cli(*argv: str) -> tuple[int, Any]:
        capfd.readouterr()
        code = main([*argv, "--config", str(cfg)])
        out = capfd.readouterr()
        every_output.extend([out.out, out.err])
        return code, out

    # ---------------- 1. before any login ----------------
    code, out = cli("github", "status")
    with api_client(cfg, hint)[0] as client:
        before_api = client.get("/api/github", headers=H).json()
    tr.add(
        "1 not signed in: status and the API name the login command",
        exit_code=code,
        status=lines(out.out),
        api=before_api,
    )
    assert code == 1
    assert before_api["configured"] is False and before_api["signed_in"] is False
    assert f"switchboard github login --config {hint}" in before_api["fix"]
    assert not gh_dir.exists()  # status never creates anything

    # ---------------- 2. no terminal, Ctrl-C, a failed login ----------------
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    no_tty, no_tty_out = cli("github", "login")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    (tmp_path / "login_mode").write_text("interrupt")
    interrupted, int_out = cli("github", "login")
    (tmp_path / "login_mode").write_text("fail")
    failed, fail_out = cli("github", "login")
    (tmp_path / "login_mode").write_text("ok")
    tr.add(
        "2 no terminal, Ctrl-C and a failed login change nothing",
        exit_codes={"no terminal": no_tty, "ctrl-c": interrupted, "failed": failed},
        no_terminal=lines(no_tty_out.err),
        ctrl_c=lines(int_out.err),
        failed=[x for x in lines(fail_out.err) if not x.startswith("error:")],
        config_unchanged=(cfg / "switchboard.yaml").read_text() == settings_text,
    )
    assert (no_tty, interrupted, failed) == (2, 130, 1)
    assert "Traceback" not in int_out.err
    assert (cfg / "switchboard.yaml").read_text() == settings_text
    assert not list(cfg.glob("switchboard.yaml.bak-*"))

    # ---------------- 3. the login (laptop default dir) ----------------
    before = len(gh_calls(log))
    code, out = cli("github", "login")
    calls = gh_calls(log)[before:]
    login_call = next(c for c in calls if c["argv"][:2] == ["auth", "login"])
    backups = sorted(cfg.glob("switchboard.yaml.bak-*"))
    new_text = (cfg / "switchboard.yaml").read_text()
    reloaded = load_config(cfg)
    tr.add(
        "3 login: default dir, token env ignored, config appended",
        exit_code=code,
        out=[stamped(x) for x in lines(out.out) if "one-time code" not in x],
        err=lines(out.err),
        gh_login_argv=login_call["argv"],
        gh_saw={
            "gh_config_dir": login_call["gh_config_dir"],
            "token_envs": login_call["token_envs"],
            "prompt_disabled": login_call["prompt_disabled"],
            "switchboard_envs": login_call["switchboard_envs"],
        },
        gh_dir_mode=mode(gh_dir),
        appended=new_text[len(settings_text) :],
        backups=len(backups),
        reloaded_gh_config_dir=str(reloaded.settings.gh_config_dir),
    )
    assert code == 0
    assert "signed in as octo" in out.out
    assert login_call["argv"] == [
        "auth", "login", "--hostname", "github.com", "--git-protocol", "https",
        "--insecure-storage",
    ]  # fmt: skip
    assert login_call["gh_config_dir"] == str(gh_dir)
    assert login_call["token_envs"] == [] and not login_call["prompt_disabled"]
    assert login_call["switchboard_envs"] == []
    assert "GH_TOKEN" in out.err  # the operator is told it was ignored
    assert mode(gh_dir) == "0o700"
    assert new_text.startswith(settings_text)  # every byte before kept
    assert len(backups) == 1 and backups[0].read_text() == settings_text
    assert reloaded.settings.gh_config_dir == gh_dir

    # ---------------- 4. status, a second login ----------------
    code, out = cli("github", "status")
    tr.add("4a status: signed in, scopes, the token env problem",
           exit_code=code, out=lines(out.out))  # fmt: skip
    assert code == 0 and "signed in as octo" in out.out
    assert "repo" in out.out and "fix: unset GH_TOKEN" in out.out
    code2, out2 = cli("github", "login")
    tr.add(
        "4b a second login keeps the config as it is",
        exit_code=code2,
        out=[x for x in lines(out2.out) if "one-time code" not in x],
        backups=len(list(cfg.glob("switchboard.yaml.bak-*"))),
    )
    assert code2 == 0
    assert (cfg / "switchboard.yaml").read_text() == new_text
    assert len(list(cfg.glob("switchboard.yaml.bak-*"))) == 1
    gh_dir.chmod(0o755)
    code3, out3 = cli("github", "status")
    gh_dir.chmod(0o700)
    tr.add("4c a loose directory mode is a problem with a fix",
           exit_code=code3, out=lines(out3.out))  # fmt: skip
    assert f"fix: chmod 700 {gh_dir}" in out3.out

    # ---------------- 5. the API and doctor ----------------
    client, _ = api_client(cfg, hint)
    with client:
        n0 = len(gh_calls(log))
        first = client.get("/api/github", headers=H)
        n1 = len(gh_calls(log))
        second = client.get("/api/github", headers=H).json()
        n2 = len(gh_calls(log))
        every_output.append(first.text)
    config = load_config(cfg)
    checks = doctor.github_checks(
        config, {}, doctor.run_command, daemon_user="me", daemon_uid=os.getuid()
    )
    tr.add(
        "5 API: signed in, cached; doctor ok",
        api=first.json(),
        gh_runs_first=n1 - n0,
        gh_runs_cached=n2 - n1,
        doctor={c.name: c.ok for c in checks},
    )
    assert first.json() == {
        "configured": True, "signed_in": True, "login": "octo", "fix": None,
    }  # fmt: skip
    assert second == first.json() and n2 == n1 and n1 > n0
    assert all(c.ok for c in checks)

    # ---------------- 6. logout ----------------
    no_yes, no_yes_out = cli("github", "logout")
    still = gh_calls(log)[-1]["argv"][:2]
    code, out = cli("github", "logout", "--yes")
    after, after_out = cli("github", "status")
    checks = doctor.github_checks(
        load_config(cfg), {}, doctor.run_command, daemon_user="me",
        daemon_uid=os.getuid(),
    )  # fmt: skip
    bad = next(c for c in checks if c.name == "github auth")
    with api_client(cfg, hint)[0] as client:
        out_api = client.get("/api/github", headers=H).json()
    every_output.append(bad.detail)
    tr.add(
        "6 logout needs --yes, keeps the directory; doctor and API say how to log in",
        exit_codes={"without --yes": no_yes, "with --yes": code, "status after": after},
        without_yes=lines(no_yes_out.err),
        logout=lines(out.out),
        status_after=lines(after_out.out),
        dir_kept=gh_dir.is_dir(),
        doctor_github_auth=bad.detail,
        api=out_api,
    )
    assert no_yes == 2 and still != ["auth", "logout"]
    assert code == 0 and after == 1 and gh_dir.is_dir()
    assert not bad.ok and f"switchboard github login --config {hint}" in bad.detail
    assert "gh auth login" not in bad.detail
    assert (
        out_api["signed_in"] is False and "switchboard github login" in out_api["fix"]
    )

    # ---------------- 7. server mode ----------------
    srv = tmp_path / "srv"
    srv.mkdir()
    monkeypatch.setattr(github_setup, "SERVER_GH_DIR", srv / "gh")
    scfg = tmp_path / "etc-switchboard"
    scfg.mkdir()
    server_text = (
        f"db_path: {tmp_path}/var/sb.db\nworktree_root: {tmp_path}/wt\n"
        "tailscale_login: me@example.com\nworker_user: sbworker\n"
        "worker_cli: /usr/local/libexec/switchboard/worker-cli\n"
    )
    (scfg / "switchboard.yaml").write_text(server_text)
    (scfg / "accounts.yaml").write_text("accounts: []\n")
    (scfg / "repos.yaml").write_text("repos: []\n")
    (scfg / "switchboard.yaml").chmod(0o444)
    scfg.chmod(0o555)  # root owns /etc/switchboard

    def server_cli(user: tuple[str, int], *argv: str) -> tuple[int, Any]:
        monkeypatch.setattr(github_setup, "current_user", lambda: user)
        capfd.readouterr()
        code = main([*argv, "--config", str(scfg)])
        out = capfd.readouterr()
        every_output.extend([out.out, out.err])
        return code, out

    try:
        n0 = len(gh_calls(log))
        srv.chmod(0o555)  # root owns /srv/switchboard: the daemon cannot mkdir
        as_root, root_out = server_cli(("root", 0), "github", "login")
        as_other, other_out = server_cli(("sbworker", 4242), "github", "login")
        missing, missing_out = server_cli(
            ("switchboard", os.getuid()), "github", "login"
        )
        ran_gh = len(gh_calls(log)) - n0
        srv.chmod(0o755)
        (srv / "gh").mkdir(mode=0o700)
        wrong_uid, wrong_out = server_cli(("switchboard", 4242), "github", "login")
        ok, ok_out = server_cli(("switchboard", os.getuid()), "github", "login")
        server_unchanged = (scfg / "switchboard.yaml").read_text() == server_text
        status, status_out = server_cli(
            ("switchboard", os.getuid()), "github", "status"
        )
    finally:
        scfg.chmod(0o755)
        srv.chmod(0o755)
    tr.add(
        "7 server: refused as root or another user; a read-only config gets the line",
        exit_codes={
            "as root": as_root,
            "as sbworker": as_other,
            "dir missing": missing,
            "dir owned by someone else": wrong_uid,
            "as the daemon user": ok,
            "status": status,
        },
        as_root=lines(root_out.err),
        as_sbworker=lines(other_out.err),
        dir_missing=lines(missing_out.err),
        wrong_owner=[stamped(x) for x in lines(wrong_out.err)],
        gh_runs_while_refused=ran_gh,
        as_daemon_user=[x for x in lines(ok_out.out) if "one-time code" not in x],
        config_unchanged=server_unchanged,
        status_out=lines(status_out.out),
    )
    assert (as_root, as_other, missing, wrong_uid, ok) == (2, 2, 2, 2, 0)
    assert ran_gh == 0
    assert f"sudo -u switchboard switchboard github login --config {scfg}" in (
        root_out.err
    )
    assert f"install -d -o switchboard -g switchboard -m 0700 {srv / 'gh'}" in (
        root_out.err
    )
    assert server_unchanged
    assert f'gh_config_dir: "{srv / "gh"}"' in ok_out.out
    assert "root owns" in ok_out.out
    # A status of a dir the config does not name yet says so.
    assert status == 0

    # ---------------- 1. (all) the token never leaves gh's files ----------------
    leaked = [i for i, text in enumerate(every_output) if TOKEN in text]
    shell_token = [
        i for i, text in enumerate(every_output) if "ghp_FROM_THE_SHELL" in text
    ]
    tr.add("8 no output carries the token",
           outputs=len(every_output), with_token=leaked,
           with_shell_token=shell_token)  # fmt: skip
    assert leaked == [] and shell_token == []
    assert TOKEN not in (cfg / "switchboard.yaml").read_text()

    rendered = json.dumps({"steps": tr.steps}, indent=2, ensure_ascii=False) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1" or not ARTIFACT.exists():
        ARTIFACT.write_text(rendered)
    assert json.loads(ARTIFACT.read_text()) == json.loads(rendered), (
        "artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    )
    # Parsed back: the artifact is plain data.
    assert yaml.safe_load(rendered)["steps"][0]["step"].startswith("1 ")
